"""Client invoices, the application side (phase G3): through the real services, on the database
of the run (SQLite locally, Postgres in CI). Hand-checked figures; every name is invented."""

from __future__ import annotations

import secrets
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from app import client_accounts as ca
from app import client_invoices as ci
from app import client_links, clients, sales
from app.client_accounts import AccountConflict, AccountForbidden, StaleRequestKey
from app.db import make_engine, make_session_factory
from app.formatting import NARROW_NBSP
from app.models import (
    AgencyDetails,
    AuditEvent,
    ClientCreditNote,
    ClientInvoice,
    ClientInvoiceLine,
    ClientInvoiceSale,
)
from app.sales import TicketInput
from tests.client_support import NOW, P1, P2, Office, sale_data
from tests.conftest import migrate

D = Decimal


@pytest.fixture
def office(db_url: str) -> Any:
    migrate(db_url)
    engine = make_engine(db_url)
    with make_session_factory(engine)() as s:
        yield Office(s, apart=True)
    engine.dispose()


def key() -> str:
    return secrets.token_urlsafe(24)


def ticket(n: int, trnc: str = "TKTT", pax: str | None = None) -> TicketInput:
    return TicketInput(
        doc_number=f"39493{n:05d}", airline="199", total_doc="21368",
        pax_name=pax or f"SYNTH/P{n}", pax_type="ADT", rloc="XYZ789", trnc=trnc,
    )  # fmt: skip


def credit(pb: str, *tickets: TicketInput, **kw: Any) -> Any:
    return sale_data("Alpha Client", P1, pb=pb, tickets=tickets or (ticket(99),), **kw)


def pay(w: Office, client_id: int, amount: str, *chosen: int) -> Any:
    written = ca.record_payment(
        w.db, w.accountant, client_id, amount=amount, method="cash",
        received_by_user_id=w.accountant.id, request_key=key(), chosen=chosen, now=NOW,
    )  # fmt: skip
    w.db.commit()
    return written


def invoice(w: Office, client_id: int, *sale_ids: int, who: Any = None, **kw: Any) -> Any:
    written = ci.create_invoice(
        w.db, who or w.accountant, client_id, sale_ids=sale_ids,
        request_key=kw.pop("request_key", key()), now=NOW, **kw,
    )  # fmt: skip
    w.db.commit()
    return written


def refused(w: Office, match: str, client_id: int, *sale_ids: int) -> None:
    with pytest.raises(AccountConflict, match=match):
        invoice(w, client_id, *sale_ids)
    w.db.rollback()


def cancel(w: Office, invoice_id: int, who: Any = None) -> Any:
    written = ci.request_credit_note(
        w.db, who or w.accountant, invoice_id, reason="prix saisi faux", request_key=key(),
        now=NOW,
    )  # fmt: skip
    w.db.commit()
    return written


def balance(w: Office, client_id: int) -> Decimal:
    return ca.get_account(w.db, w.accountant, client_id).balance


def alpha(w: Office) -> tuple[int, int, int, int]:
    """Alpha: A 10 000 on credit (two tickets), B 5 000 on credit, C 7 000 cash; 4 000 paid."""
    a = w.swept("Alpha Client", P1, pb="10000", tickets=(ticket(1), ticket(2, pax="SYNTH/DEUX")))
    b = w.swept("Alpha Client", P1, pb="5000", tickets=(ticket(3),))
    c = w.swept("Alpha Client", P1, pb="7000", payment_method="cash", tickets=(ticket(4),))
    cid = w.client_of(a).id  # type: ignore[union-attr]
    pay(w, cid, "4000")
    return cid, a, b, c


# --- creating -----------------------------------------------------------------------------------


def test_an_invoice_lists_each_ticket_the_total_what_was_paid_and_what_remains(
    office: Office,
) -> None:
    cid, a, b, c = alpha(office)
    office.db.add(
        AgencyDetails(
            agency_id=office.agency_id, name_fr="Agence Test", name_ar="وكالة تجريبية",
            bankily="22 33 44 55", updated_by_user_id=office.manager.id,
        )
    )  # fmt: skip
    office.db.commit()
    before = balance(office, cid)
    new = ci.new_invoice(office.db, office.accountant, cid)
    assert [x.sale.sale_id for x in new.ok] == [a, b] and new.refused == ()  # C is paid
    written = invoice(office, cid, b, a)
    inv: ClientInvoice = written.row
    assert written.created and inv.number == "FA2612-0001"
    assert (inv.issued_on, inv.due_on) == (date(2026, 12, 17), date(2027, 1, 1))
    assert (inv.total, inv.paid, inv.remaining) == (D(15000), D(4000), D(11000))
    assert (inv.client_name, inv.client_phone) == ("Alpha Client", P1)
    assert inv.agency_block == {
        "name": "Agence Test", "name_ar": "وكالة تجريبية", "bankily": "22 33 44 55",
    }  # fmt: skip
    lines = office.db.scalars(select(ClientInvoiceLine).order_by(ClientInvoiceLine.position)).all()
    assert [(x.sale_id, x.doc_number, x.amount, x.paid, x.remaining) for x in lines] == [
        (a, "3949300001", D(10000), D(4000), D(6000)),
        (a, "3949300002", D(0), D(0), D(0)),  # one price, on the first ticket
        (b, "3949300003", D(5000), D(0), D(5000)),
    ]
    assert lines[1].pax_name == "SYNTH/DEUX" and lines[0].rloc == "XYZ789"
    assert balance(office, cid) == before == D(11000)  # an invoice moves no balance
    assert c not in {x.sale_id for x in lines}
    [event] = office.db.scalars(
        select(AuditEvent).where(AuditEvent.event_type == "client_invoice_issued")
    ).all()
    assert event.details["number"] == "FA2612-0001" and event.details["sale_ids"] == [a, b]
    assert "Alpha" not in str(event.details) and P1 not in str(event.details)


def test_a_double_click_issues_one_invoice_and_a_reused_form_is_refused(office: Office) -> None:
    cid, a, b, _c = alpha(office)
    same = key()
    first = invoice(office, cid, a, request_key=same)
    again = invoice(office, cid, a, request_key=same)
    assert first.created and not again.created and again.row.id == first.row.id
    with pytest.raises(StaleRequestKey):
        invoice(office, cid, b, request_key=same)
    office.db.rollback()
    assert len(office.db.scalars(select(ClientInvoice.id)).all()) == 1


def test_a_sale_goes_on_one_live_invoice_and_numbers_run_on(office: Office) -> None:
    cid, a, b, _c = alpha(office)
    invoice(office, cid, a)
    refused(office, "déjà sur la facture FA2612-0001", cid, a, b)
    second = invoice(office, cid, b)
    assert second.row.number == "FA2612-0002"
    assert ci.new_invoice(office.db, office.accountant, cid).ok == ()


def test_what_may_not_go_on_an_invoice_is_said_and_refused(office: Office) -> None:
    cid, a, _b, c = alpha(office)
    pay(office, cid, "6000")  # A is paid now
    refused(office, "n'est plus à facturer", cid, a)  # paid
    refused(office, "n'est plus à facturer", cid, c)  # a counter sale
    other = office.found("Beta Client", P2, pb="3000")
    beta_sale = ci.new_invoice(office.db, office.accountant, other.id).ok[0].sale.sale_id
    refused(office, "n'est plus à facturer", cid, beta_sale)  # another client's sale
    # waiting: the same phone, another name
    waiting = office.sell("Alpha Autre", P1, pb="2000")
    office.sweep()
    # a credit sale holding a cancelled ticket
    fix = office.swept("Alpha Client", P1, pb="3000", tickets=(ticket(5), ticket(6, "CANX")))
    # said paid at the counter: on credit, then « Espèces »
    said = office.swept("Alpha Client", P1, pb="1500", tickets=(ticket(7),))
    office.edit(said, credit("1500", ticket(7), payment_method="cash"))
    office.sweep()
    new = ci.new_invoice(office.db, office.accountant, cid)
    why = {x.sale.sale_id: x.refusal for x in new.refused}
    assert why[waiting] == ci.WAITING and why[fix] == ci.TO_CORRECT and why[said] == ci.SAID_PAID
    refused(office, "Ventes sans client", cid, waiting)
    refused(office, "billet annulé", cid, fix)
    refused(office, "dite payée au comptoir", cid, said)
    with pytest.raises(ca.ClientAccountError, match="au moins une vente"):
        invoice(office, cid)


def test_cash_given_back_beyond_what_a_sale_allows_keeps_it_off_an_invoice(office: Office) -> None:
    office.swept("Alpha Client", P1, pb="300", tickets=(ticket(8),))
    a = office.swept("Alpha Client", P1, pb="1000", payment_method="cash", tickets=(ticket(9),))
    cid = office.client_of(a).id  # type: ignore[union-attr]
    office.edit(a, credit("600", ticket(9), payment_method="cash"))
    office.sweep()
    ca.request_refund(
        office.db, office.manager, cid, amount="400", method="cash", reason="billet remboursé",
        request_key=key(), sale_id=a, now=NOW,
    )  # fmt: skip
    office.db.commit()
    office.edit(a, credit("1000", ticket(9)))  # put on « Crédit »: the 400 is owed on top
    office.sweep()
    [refusal] = [x for x in ci.new_invoice(office.db, office.accountant, cid).refused]
    assert refusal.sale.sale_id == a and refusal.refusal == ci.COUNTER_DEBT
    refused(office, "rendu au comptoir", cid, a)


def test_an_agent_cannot_invoice(office: Office) -> None:
    cid, a, _b, _c = alpha(office)
    with pytest.raises(AccountForbidden):
        invoice(office, cid, a, who=office.staff)


# --- frozen, and the sales that change --------------------------------------------------------


def test_an_invoiced_sale_keeps_its_client_and_the_message_names_the_invoice(
    office: Office,
) -> None:
    cid, a, _b, _c = alpha(office)
    other = office.found("Beta Client", P2, pb="3000")
    invoice(office, cid, a)
    assert not client_links.may_change_client(office.db, office.agency_id, a)
    link = office.link(a)
    with pytest.raises(clients.ClientConflict, match="facture FA2612-0001.*Annuler par un avoir"):
        clients.attach_sale(
            office.db, office.accountant, a, other.id, seen_version=link.sale_version,
            seen_client=cid, now=NOW,
        )  # fmt: skip
    office.db.rollback()
    assert office.client_of(a).id == cid  # type: ignore[union-attr]


def test_a_payment_since_shows_beside_the_frozen_invoice(office: Office) -> None:
    cid, a, b, _c = alpha(office)
    inv = invoice(office, cid, a, b).row
    pay(office, cid, "8000")
    page = ci.get_invoice(office.db, office.accountant, inv.id)
    assert (page.view.invoice.paid, page.view.invoice.remaining) == (D(4000), D(11000))
    assert (page.view.paid_today, page.view.remaining_today) == (D(12000), D(3000))
    assert page.view.status == ci.STATUS_PARTLY and not page.view.changed
    pay(office, cid, "3000")
    assert ci.get_invoice(office.db, office.accountant, inv.id).view.status == ci.STATUS_PAID


def test_a_sale_changed_after_its_invoice_is_flagged_with_what_differs(office: Office) -> None:
    cid, a, b, _c = alpha(office)
    inv = invoice(office, cid, a, b).row
    office.edit(b, credit("4500", ticket(3)))
    office.sweep()
    view = ci.get_invoice(office.db, office.accountant, inv.id).view
    assert view.differences == (
        (
            b,
            f"P.B modifié : 5{NARROW_NBSP}000 MRU sur la facture, "
            f"4{NARROW_NBSP}500 MRU aujourd'hui",
        ),
    )
    assert view.invoice.total == D(15000)  # the invoice keeps its lines
    sales.void_sale(office.db, office.manager, a, "annulée pour le test", now=NOW)
    office.db.commit()
    view = ci.get_invoice(office.db, office.accountant, inv.id).view
    assert (a, ci.DIFF_VOIDED) in view.differences
    office.edit(b, credit("4500", ticket(3), ticket(10, "CANX")))
    office.sweep()
    found = dict(ci.get_invoice(office.db, office.accountant, inv.id).view.differences)
    assert ci.DIFF_TICKETS in found.values() or (b, ci.DIFF_CANCELLED) in found.items()
    acc = ca.get_account(office.db, office.accountant, cid)
    [listed] = ci.invoices_of(office.db, office.accountant, acc)
    assert listed.changed
    assert ci.invoice_list(office.db, office.accountant).changed == 1


def test_differences_compares_the_printed_lines_with_the_sale_now() -> None:
    line = ClientInvoiceLine(
        sale_id=1, sale_version=1, sale_day=date(2026, 12, 1), first_of_sale=True,
        doc_number="3949300001", pax_name="SYNTH/UN", amount=D(1000), paid=D(0),
        remaining=D(1000),
    )  # fmt: skip
    now = ca.SaleRow(
        sale_id=1, version_no=2, day=date(2026, 12, 1), tickets=(("3949300001", "SYNTH/UN"),),
        pb=D(1000), payment_method="credit", on_credit=True, to_correct=False, owner=7,
        linked=True, waiting=None,
    )  # fmt: skip
    assert ci.differences([line], now, None, 7) == ()
    assert ci.differences([line], now, None, 8) == (ci.DIFF_CLIENT,)
    assert ci.differences([line], None, ci.DIFF_PARTNER, 7) == (ci.DIFF_PARTNER,)
    moved = ca.SaleRow(**{**now.__dict__, "day": date(2026, 12, 2)})
    assert ci.differences([line], moved, None, 7) == (
        "date de vente modifiée : 1 décembre 2026 sur la facture, 2 décembre 2026 aujourd'hui",
    )
    renamed = ca.SaleRow(**{**now.__dict__, "client_changed": True})
    assert ci.differences([line], renamed, None, 7) == (ci.DIFF_IDENTITY,)


# --- credit notes -------------------------------------------------------------------------------


def test_the_accountants_credit_note_waits_for_the_manager_then_frees_the_sales(
    office: Office,
) -> None:
    cid, a, b, _c = alpha(office)
    inv = invoice(office, cid, a, b).row
    before = balance(office, cid)
    asked = cancel(office, inv.id)
    assert asked.row.needs_approval
    assert not client_links.may_change_client(office.db, office.agency_id, a)
    assert ci.get_invoice(office.db, office.accountant, inv.id).view.status == (
        ci.STATUS_CANCEL_PENDING
    )
    with pytest.raises(AccountConflict, match="attend déjà"):
        cancel(office, inv.id)
    office.db.rollback()
    [waiting] = ci.waiting_requests(office.db, office.manager)
    assert waiting.invoice.id == inv.id and waiting.client.id == cid
    with pytest.raises(AccountForbidden):  # the manager only
        ci.decide_credit_note(office.db, office.accountant, asked.row.id, decision="approve")
    office.db.rollback()
    ci.decide_credit_note(office.db, office.manager, asked.row.id, decision="approve", now=NOW)
    office.db.commit()
    [note] = office.db.scalars(select(ClientCreditNote)).all()
    assert (note.number, note.total, note.invoice_id) == ("AV2612-0001", D(15000), inv.id)
    assert note.client_name == "Alpha Client" and note.reason == "prix saisi faux"
    assert client_links.may_change_client(office.db, office.agency_id, a)
    assert balance(office, cid) == before  # cancelling an invoice never moves a balance
    assert ci.get_invoice(office.db, office.accountant, inv.id).view.status == ci.STATUS_CANCELLED
    again = invoice(office, cid, a, b)  # the sales are free again
    assert again.row.number == "FA2612-0002"
    with pytest.raises(AccountConflict, match="déjà annulée"):
        cancel(office, inv.id)
    office.db.rollback()
    held = office.db.scalars(
        select(ClientInvoiceSale).where(ClientInvoiceSale.released_at.is_(None))
    ).all()
    assert {h.invoice_id for h in held} == {again.row.id}


def test_the_managers_credit_note_counts_at_once_and_a_rejection_says_why(office: Office) -> None:
    cid, a, b, _c = alpha(office)
    first = invoice(office, cid, a).row
    second = invoice(office, cid, b).row
    asked = cancel(office, first.id)
    with pytest.raises(ca.ClientAccountError):  # a rejection needs a reason
        ci.decide_credit_note(office.db, office.manager, asked.row.id, decision="reject")
    office.db.rollback()
    ci.decide_credit_note(
        office.db, office.manager, asked.row.id, decision="reject", note="la facture est juste",
        now=NOW,
    )  # fmt: skip
    office.db.commit()
    assert ci.get_invoice(office.db, office.accountant, first.id).view.status == ci.STATUS_PARTLY
    own = cancel(office, second.id, who=office.manager)
    assert not own.row.needs_approval
    [note] = office.db.scalars(select(ClientCreditNote)).all()
    assert note.invoice_id == second.id and note.number == "AV2612-0001"
    assert client_links.may_change_client(office.db, office.agency_id, b)
    assert not client_links.may_change_client(office.db, office.agency_id, a)


def test_the_list_puts_the_unpaid_first_and_finds_by_number_or_client(office: Office) -> None:
    cid, a, b, _c = alpha(office)
    beta = office.found("Beta Client", P2, pb="3000")
    beta_sale = ci.new_invoice(office.db, office.accountant, beta.id).ok[0].sale.sale_id
    paid = invoice(office, cid, a).row
    pay(office, cid, "6000")  # A is paid now
    unpaid = invoice(office, beta.id, beta_sale).row
    gone = invoice(office, cid, b).row
    cancel(office, gone.id, who=office.manager)
    found = ci.invoice_list(office.db, office.accountant, today=NOW.date())
    assert [v.invoice.id for v in found.rows] == [unpaid.id, paid.id, gone.id]
    assert [v.status for v in found.rows] == [ci.STATUS_UNPAID, ci.STATUS_PAID, ci.STATUS_CANCELLED]
    assert found.clients[cid].name == "Alpha Client"
    by_number = ci.invoice_list(office.db, office.accountant, "fa2612-0002")
    assert [v.invoice.id for v in by_number.rows] == [unpaid.id]
    by_note = ci.invoice_list(office.db, office.accountant, "AV2612")
    assert [v.invoice.id for v in by_note.rows] == [gone.id]
    by_name = ci.invoice_list(office.db, office.accountant, "beta")
    assert [v.invoice.id for v in by_name.rows] == [unpaid.id]
    assert not ci.invoice_list(office.db, office.accountant, "zzz").rows


# --- the review of G3 -------------------------------------------------------------------------


def test_m1_another_client_typed_on_an_invoiced_sale_is_flagged_everywhere(office: Office) -> None:
    """B stays on Alpha (the invoice freezes it), but the sale now names Beta: said, not hidden."""
    cid, _a, b, _c = alpha(office)
    office.found("Beta Client", P2, pb="3000")
    inv = invoice(office, cid, b).row
    office.edit(b, sale_data("Beta Client", P2, pb="5000", tickets=(ticket(3),)))
    office.sweep()
    assert office.client_of(b).id == cid  # type: ignore[union-attr]
    view = ci.get_invoice(office.db, office.accountant, inv.id).view
    assert view.differences == ((b, ci.DIFF_IDENTITY),)
    acc = ca.get_account(office.db, office.accountant, cid)
    [listed] = ci.invoices_of(office.db, office.accountant, acc)
    assert listed.differences == ((b, ci.DIFF_IDENTITY),)
    assert ci.invoice_list(office.db, office.accountant).changed == 1
    # a new phone alone is a change too; the same name and phone again is none
    office.edit(b, sale_data("Alpha Client", P2, pb="5000", tickets=(ticket(3),)))
    office.sweep()
    assert ci.get_invoice(office.db, office.accountant, inv.id).view.changed
    office.edit(b, sale_data("Alpha Client", P1, pb="5000", tickets=(ticket(3),)))
    office.sweep()
    assert not ci.get_invoice(office.db, office.accountant, inv.id).view.changed


def test_m2_an_invoice_whose_sales_no_longer_count_is_to_cancel_never_paid(
    office: Office,
) -> None:
    cid, a, b, _c = alpha(office)
    paid = invoice(office, cid, a).row
    voided = invoice(office, cid, b).row
    pay(office, cid, "6000")  # A is paid
    sales.void_sale(office.db, office.manager, b, "annulée pour le test", now=NOW)
    office.db.commit()
    view = ci.get_invoice(office.db, office.accountant, voided.id).view
    assert view.remaining_today == 0  # nothing of it counts on the account any more
    assert view.status == ci.STATUS_TO_CANCEL and view.to_cancel
    assert ci.STATUS_LABELS[view.status] == "À annuler par un avoir"
    assert ci.get_invoice(office.db, office.accountant, paid.id).view.status == ci.STATUS_PAID
    assert not ci.get_invoice(office.db, office.accountant, paid.id).view.to_cancel
    found = ci.invoice_list(office.db, office.accountant, today=NOW.date())
    assert [v.invoice.id for v in found.rows] == [voided.id, paid.id]  # before the paid ones
    acc = ca.get_account(office.db, office.accountant, cid)
    shown = {v.invoice.id: v.status for v in ci.invoices_of(office.db, office.accountant, acc)}
    assert shown[voided.id] == ci.STATUS_TO_CANCEL
    cancel(office, voided.id)  # the accountant's request waits: its own status
    view = ci.get_invoice(office.db, office.accountant, voided.id).view
    assert view.status == ci.STATUS_CANCEL_PENDING and view.to_cancel
    found = ci.invoice_list(office.db, office.accountant, today=NOW.date())
    assert [v.invoice.id for v in found.rows] == [voided.id, paid.id]


@pytest.mark.parametrize("change", ["partner", "cancelled"])
def test_m2_a_sale_turned_partner_or_waiting_for_its_price_makes_it_to_cancel(
    office: Office, change: str
) -> None:
    cid, _a, b, _c = alpha(office)
    inv = invoice(office, cid, b).row
    if change == "partner":
        office.edit(b, office.partner_data())
    else:
        office.edit(b, credit("5000", ticket(3, "CANX")))
    office.sweep()
    view = ci.get_invoice(office.db, office.accountant, inv.id).view
    assert view.status == ci.STATUS_TO_CANCEL and view.to_cancel
    assert view.changed


def test_m2_a_price_lowered_then_paid_is_not_shown_as_paid(office: Office) -> None:
    """Printed 5 000, P.B lowered to 3 000, 3 000 paid: nothing is owed, but the invoice asks
    for 5 000. Not « Payée »: « À annuler par un avoir »."""
    cid, _a, b, _c = alpha(office)
    inv = invoice(office, cid, b).row
    office.edit(b, credit("3000", ticket(3)))
    office.sweep()
    pay(office, cid, "3000", b)
    view = ci.get_invoice(office.db, office.accountant, inv.id).view
    assert (view.paid_today, view.remaining_today) == (D(3000), D(0))
    assert view.status == ci.STATUS_TO_CANCEL and view.to_cancel and view.changed
    found = ci.invoice_list(office.db, office.accountant, today=NOW.date())
    assert found.rows[0].status == ci.STATUS_TO_CANCEL


def test_m2_a_price_raised_then_paid_is_paid(office: Office) -> None:
    cid, _a, b, _c = alpha(office)
    inv = invoice(office, cid, b).row
    office.edit(b, credit("6000", ticket(3)))
    office.sweep()
    pay(office, cid, "6000", b)
    view = ci.get_invoice(office.db, office.accountant, inv.id).view
    assert view.status == ci.STATUS_PAID and not view.to_cancel and view.changed

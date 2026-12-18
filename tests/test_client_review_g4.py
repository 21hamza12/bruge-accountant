"""G4, part 1: the carry-overs from the reviews of G2 and G3, through the real services (SQLite
locally, Postgres in CI). An invoice whose sales ask for less than it printed is « à annuler »;
a ticket already on another live invoice warns and needs a confirmation. Every name is
invented."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from app import client_accounts as ca
from app import client_invoices as ci
from app import sales
from app.client_accounts import AccountConflict
from app.models import AuditEvent
from tests.client_support import NOW, P1, REASON, Office
from tests.test_client_invoices import credit, invoice, key, office, pay, ticket

__all__ = ["office"]
D = Decimal


def view_of(w: Office, client_id: int, invoice_id: int) -> ci.InvoiceView:
    acc = ca.get_account(w.db, w.accountant, client_id)
    return next(v for v in ci.invoices_of(w.db, w.accountant, acc) if v.invoice.id == invoice_id)


def one(w: Office, pb: str, n: int) -> tuple[int, int]:
    sale = w.swept("Alpha Client", P1, pb=pb, tickets=(ticket(n),))
    client = w.client_of(sale)
    assert client is not None
    return client.id, sale


# --- b. an invoice whose price was lowered after printing -----------------------------------------


def test_a_price_lowered_on_an_unpaid_invoice_makes_it_to_cancel(office: Office) -> None:
    cid, sale = one(office, "10000", 1)
    inv = invoice(office, cid, sale).row
    assert not view_of(office, cid, inv.id).to_cancel
    office.edit(sale, credit("6000", ticket(1)))
    v = view_of(office, cid, inv.id)
    assert (v.paid_today, v.remaining_today) == (D(0), D(6000))
    assert v.to_cancel and v.status == ci.STATUS_TO_CANCEL


def test_a_price_lowered_on_a_part_paid_invoice_makes_it_to_cancel(office: Office) -> None:
    cid, sale = one(office, "10000", 2)
    inv = invoice(office, cid, sale).row
    pay(office, cid, "2000")
    assert view_of(office, cid, inv.id).status == ci.STATUS_PARTLY
    office.edit(sale, credit("8000", ticket(2)))
    v = view_of(office, cid, inv.id)
    assert (v.paid_today, v.remaining_today) == (D(2000), D(6000))
    assert v.to_cancel


@pytest.mark.parametrize("paid", ["0", "3000", "10000"])
def test_a_normal_invoice_is_never_to_cancel(office: Office, paid: str) -> None:
    cid, sale = one(office, "10000", 3)
    first = invoice(office, cid, sale).row
    if paid != "0":
        pay(office, cid, paid)
    v = view_of(office, cid, first.id)
    assert not v.to_cancel
    assert v.paid_today + v.remaining_today == first.total  # type: ignore[operator]


def test_a_price_raised_after_printing_is_not_to_cancel(office: Office) -> None:
    cid, sale = one(office, "10000", 4)
    inv = invoice(office, cid, sale).row
    pay(office, cid, "1000")
    office.edit(sale, credit("12000", ticket(4)))
    v = view_of(office, cid, inv.id)
    assert not v.to_cancel and v.remaining_today == D(11000) and v.changed


# --- c. a ticket already on another live invoice ---------------------------------------------------


def _reentered(w: Office) -> tuple[int, Any, int]:
    """A sale invoiced, voided, then entered again as a new sale with the same ticket."""
    cid, first = one(w, "9000", 7)
    inv = invoice(w, cid, first).row
    sales.void_sale(w.db, w.manager, first, REASON, now=NOW)
    w.db.commit()
    again = w.swept("Alpha Client", P1, pb="9000", tickets=(ticket(7),))
    return cid, inv, again


def test_a_ticket_on_another_live_invoice_warns_and_names_it(office: Office) -> None:
    cid, inv, again = _reentered(office)
    new = ci.new_invoice(office.db, office.accountant, cid)
    [twin] = new.duplicates
    assert twin.sale.sale_id == again and twin.ok
    assert twin.duplicates == ((ticket(7).doc_number, inv.number),)
    assert inv.number in ci.duplicate_text(twin)


def test_creating_it_needs_the_explicit_tick(office: Office) -> None:
    cid, inv, again = _reentered(office)
    with pytest.raises(AccountConflict, match=inv.number):
        invoice(office, cid, again)
    office.db.rollback()
    done = invoice(office, cid, again, confirm_duplicates=True)
    assert done.created and done.row.number != inv.number
    [event] = [
        e
        for e in office.db.query(AuditEvent).all()
        if e.event_type == "client_invoice_issued" and e.details.get("invoice_id") == done.row.id
    ]
    assert event.details["duplicate_sale_ids"] == [again]


def test_a_ticket_whose_invoice_was_cancelled_does_not_warn(office: Office) -> None:
    cid, inv, again = _reentered(office)
    ci.request_credit_note(
        office.db, office.manager, inv.id, reason="vente annulée", request_key=key(), now=NOW
    )
    office.db.commit()
    assert ci.new_invoice(office.db, office.accountant, cid).duplicates == ()
    assert invoice(office, cid, again).created


def test_an_ordinary_new_invoice_has_no_warning(office: Office) -> None:
    cid, first = one(office, "5000", 8)
    invoice(office, cid, first)
    second = office.swept("Alpha Client", P1, pb="5000", tickets=(ticket(9),))
    assert ci.new_invoice(office.db, office.accountant, cid).duplicates == ()
    assert invoice(office, cid, second).created

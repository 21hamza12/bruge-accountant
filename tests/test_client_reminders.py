"""Prepared reminders to clients (G5, decision 8: the app prepares the message, a person sends
it), the application side: through the real services on the database of the run (SQLite
locally, Postgres in CI). Hand-checked figures; every name is invented."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import event, update
from sqlalchemy.orm import Session

from app import client_accounts as ca
from app import client_invoices as ci
from app import client_reminders as rem
from app import client_reports as cr
from app import clients, sales
from app.client_accounts import AccountConflict, AccountForbidden, AccountNotFound
from app.formatting import NARROW_NBSP
from app.models import Agency, Client
from app.tenancy import bind_owner
from tests.client_support import NOW, P1, P2, REASON, TODAY, Office
from tests.test_client_invoices import credit, invoice, key, office, pay, ticket

__all__ = ["office"]
D = Decimal


def plain(value: str) -> str:
    return value.replace(NARROW_NBSP, " ")


def alpha(w: Office) -> tuple[int, list[int]]:
    """Alpha: three credit sales of 10 000, 5 000 and 7 000, each on its own invoice."""
    made = [
        w.swept("Alpha Client", P1, pb=pb, tickets=(ticket(n),))
        for pb, n in (("10000", 601), ("5000", 602), ("7000", 603))
    ]
    cid = w.client_of(made[0]).id  # type: ignore[union-attr]
    return cid, [invoice(w, cid, s).row.id for s in made]


def test_a_reminder_asks_what_remains_today_never_the_printed_total(office: Office) -> None:
    cid, (i1, i2, i3) = alpha(office)
    pay(office, cid, "4000")  # goes to the oldest: 10 000 → 6 000 left
    found = rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY)
    assert [(r.invoice.id, r.remaining) for r in found.rows] == [
        (i1, D(6000)), (i2, D(5000)), (i3, D(7000)),
    ]  # fmt: skip
    assert found.total == D(18000) and not found.empty
    text = plain(found.text)
    assert "18 000 MRU" in text and "6 000 MRU" in text
    assert "10 000" not in text  # the printed total of the first invoice is never asked
    first = found.rows[0].invoice
    assert first.number in text and "Alpha Client" in text


def test_the_same_figures_as_the_unpaid_invoices(office: Office) -> None:
    cid, _ids = alpha(office)
    office.swept("Beta Client", P2, pb="3000", tickets=(ticket(604),))
    pay(office, cid, "2500")
    unpaid = cr.unpaid_invoices(office.db, office.accountant, today=TODAY)
    [group] = [g for g in unpaid.groups if g.client.id == cid]
    found = rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY)
    assert sorted((r.invoice.id, r.paid, r.remaining) for r in found.rows) == sorted(
        (r.invoice.id, r.paid, r.remaining) for r in group.rows
    )
    assert found.total == group.remaining


def test_overdue_invoices_come_first(office: Office) -> None:
    early = office.swept("Alpha Client", P1, pb="1000", tickets=(ticket(611),))
    cid = office.client_of(early).id  # type: ignore[union-attr]
    late_sale = office.swept("Alpha Client", P1, pb="2000", tickets=(ticket(612),))
    first = invoice(office, cid, early).row  # due NOW + 15 days
    later = ci.create_invoice(
        office.db, office.accountant, cid, sale_ids=(late_sale,), request_key=key(),
        now=NOW + timedelta(days=20),
    ).row  # fmt: skip
    office.db.commit()
    day = first.due_on + timedelta(days=3)  # the first overdue, the second not yet due
    found = rem.prepare_reminder(office.db, office.accountant, cid, today=day)
    assert [r.invoice.id for r in found.rows] == [first.id, later.id]
    assert [r.days_overdue for r in found.rows] == [3, 0]
    assert found.overdue == 1
    text = plain(found.text)
    assert text.index(first.number) < text.index(later.number)
    assert "en retard de 3 jours" in text
    assert "échéance" in text


def test_an_invoice_to_cancel_or_waiting_for_its_credit_note_is_left_out(office: Office) -> None:
    cid, (i1, i2, i3) = alpha(office)
    acc = ca.get_account(office.db, office.accountant, cid)
    sale_of = {
        v.invoice.id: v.sale_ids[0] for v in ci.invoices_of(office.db, office.accountant, acc)
    }
    office.edit(
        sale_of[i1], credit("8000", ticket(601))
    )  # price lowered: « À annuler par un avoir »
    ci.request_credit_note(
        office.db, office.accountant, i2, reason="facture fausse", request_key=key(), now=NOW
    )  # waits for the manager
    office.db.commit()
    found = rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY)
    assert [r.invoice.id for r in found.rows] == [i3]
    assert sorted(r.invoice.id for r in found.apart) == [i1, i2]
    assert found.total == D(7000)
    text = found.text
    for number in (r.invoice.number for r in found.apart):
        assert number not in text


def test_a_said_paid_sale_keeps_its_line_without_the_mention_in_the_text(office: Office) -> None:
    cid, (i1, i2, _i3) = alpha(office)
    acc = ca.get_account(office.db, office.accountant, cid)
    sale_of = {
        v.invoice.id: v.sale_ids[0] for v in ci.invoices_of(office.db, office.accountant, acc)
    }
    office.edit(sale_of[i2], credit("5000", ticket(602), payment_method="cash"))  # said paid
    found = rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY)
    said = [r for r in found.rows if r.said_paid]
    assert [r.invoice.id for r in said] == [i2] and found.said_paid == 1
    # the mention speaks to the accountant (the page shows it): never in what the client gets
    assert said[0].invoice.number in found.text
    assert "Dite payée" not in found.text and "enregistrez le paiement" not in found.text
    assert found.total == D(22000)  # still owed: the line stays, only the mention is left out


def test_a_provisional_sale_is_skipped_entirely(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sale that waits for a person (« vente à vérifier »), counted on its former client's
    account only while it waits, is never asked for: neither its amount nor its tickets. (A
    sale on a live invoice keeps its client, so the account is marked here by hand, as the G4
    test of ``row_today`` does.)"""
    sale = office.swept("Alpha Client", P1, pb="9000", tickets=(ticket(621),))
    cid = office.client_of(sale).id  # type: ignore[union-attr]
    other = office.swept("Alpha Client", P1, pb="4000", tickets=(ticket(622),))
    invoice(office, cid, sale)
    invoice(office, cid, other)
    real = ca.get_account

    def waiting(*a: Any, **k: Any) -> ca.ClientAccount:
        acc = real(*a, **k)
        lines = tuple(
            replace(x, provisional=True) if x.item_id == sale else x for x in acc.totals.lines
        )
        return replace(acc, totals=replace(acc.totals, lines=lines))

    monkeypatch.setattr(ca, "get_account", waiting)
    found = rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY)
    assert found.total == D(4000) and found.provisional == 1 and len(found.rows) == 1
    assert "9 000" not in plain(found.text) and str(ticket(621).doc_number) not in found.text


def test_nothing_to_remind_is_an_empty_state_not_an_empty_letter(office: Office) -> None:
    sale = office.swept("Alpha Client", P1, pb="3000", tickets=(ticket(631),))
    cid = office.client_of(sale).id  # type: ignore[union-attr]
    found = rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY)
    assert found.empty and found.rows == () and found.text == ""
    invoice(office, cid, sale)
    pay(office, cid, "3000")
    paid = rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY)
    assert paid.empty and paid.text == ""


def test_an_agent_is_refused_and_another_agencys_client_is_not_found(office: Office) -> None:
    cid, _ids = alpha(office)
    with pytest.raises(AccountForbidden):
        rem.prepare_reminder(office.db, office.staff, cid, today=TODAY)
    office.db.rollback()
    other = Office(office.db, "agence-h", tail=2)
    with pytest.raises(AccountNotFound):
        rem.prepare_reminder(office.db, other.accountant, cid, today=TODAY)


def test_a_merged_client_is_a_conflict_and_its_invoices_are_on_the_kept_one(
    office: Office,
) -> None:
    cid, _ids = alpha(office)
    bis_sale = office.swept("Autre Client", P2, pb="2000", tickets=(ticket(641),))
    bis = office.client_of(bis_sale).id  # type: ignore[union-attr]
    invoice(office, bis, bis_sale)
    clients.merge_clients(office.db, office.accountant, keep_id=cid, merge_id=bis, now=NOW)
    office.db.commit()
    with pytest.raises(AccountConflict):
        rem.prepare_reminder(office.db, office.accountant, bis, today=TODAY)
    found = rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY)
    assert found.total == D(24000) and len(found.rows) == 4


def test_the_text_names_the_agency_and_how_to_pay(office: Office) -> None:
    cid, _ids = alpha(office)
    found = rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY)
    text = found.text
    assert text.startswith("Objet : relance")
    assert found.block["name"] in text
    assert "Si vous avez déjà réglé" in text
    assert "⁨Alpha Client⁩" in text  # the name isolated: Arabic prints in its sense


def test_control_and_format_characters_never_reach_the_isolated_names(office: Office) -> None:
    """Whatever was stored: a PDI (U+2069) would close the isolate early, an override (U+202E)
    would reorder the rest of the message once pasted."""
    cid, _ids = alpha(office)
    office.db.execute(
        update(Client).where(Client.id == cid).values(name="Alpha\u2069\u202e Client\x07")
    )
    office.db.commit()
    # Only the platform owner's binding may change an agency row (migration 0026).
    with Session(office.db.get_bind()) as owner_db:
        bind_owner(owner_db, 1)
        owner_db.execute(
            update(Agency)
            .where(Agency.id == office.agency_id)
            .values(name="\u202eAgence\u2069 Test")
        )
        owner_db.commit()
    office.db.expire_all()
    text = rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY).text
    assert "\u202e" not in text and "\x07" not in text
    assert text.count("\u2068") == 2 and text.count("\u2069") == 2  # one pair per name
    assert "\u2068Alpha Client\u2069" in text and "\u2068Agence Test\u2069" in text


def test_a_voided_sale_makes_its_invoice_to_cancel_and_out_of_the_reminder(office: Office) -> None:
    cid, (i1, _i2, _i3) = alpha(office)
    acc = ca.get_account(office.db, office.accountant, cid)
    sale_of = {
        v.invoice.id: v.sale_ids[0] for v in ci.invoices_of(office.db, office.accountant, acc)
    }
    sales.void_sale(office.db, office.manager, sale_of[i1], REASON, now=NOW)
    office.db.commit()
    found = rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY)
    assert i1 not in [r.invoice.id for r in found.rows] and found.total == D(12000)
    assert [r.invoice.id for r in found.apart] == [i1]


def test_the_reminder_reads_a_fixed_number_of_statements(office: Office) -> None:
    cid, _ids = alpha(office)
    seen: list[str] = []

    def count(*args: object) -> None:
        seen.append(str(args[2]))

    engine = office.db.get_bind()
    rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY)
    event.listen(engine, "before_cursor_execute", count)
    try:
        rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY)
        few = len(seen)
        more = [
            office.swept("Alpha Client", P1, pb="1000", tickets=(ticket(650 + n),))
            for n in range(4)
        ]
        for s in more:
            invoice(office, cid, s)
        # as before the first count: one uncounted read, so the statements a new transaction
        # opens with on Postgres (the tenant bound again after the commit) are not counted
        rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY)
        seen.clear()
        rem.prepare_reminder(office.db, office.accountant, cid, today=TODAY)
        assert len(seen) == few
    finally:
        event.remove(engine, "before_cursor_execute", count)

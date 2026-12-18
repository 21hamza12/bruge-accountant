"""« Factures impayées » and « Situation de client » (phase G4), the application side: through
the real services on the database of the run (SQLite locally, Postgres in CI). Hand-checked
figures; every name is invented."""

from __future__ import annotations

import html
import io
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import openpyxl
import pytest
from sqlalchemy import event, func, select, text

from app import client_accounts as ca
from app import client_alerts, clients, sales, tenancy
from app import client_invoices as ci
from app import client_reports as cr
from app import export_client_reports as export
from app.client_accounts import AccountForbidden, ClientAccountError
from app.client_ledger import KIND_SALE, AccountTotals, Line
from app.client_situation import (
    MOVE_CANCELLATION,
    MOVE_PAYMENT,
    MOVE_REFUND,
    MOVE_SALE,
    balance_at,
    situation,
)
from app.models import Client, ClientInvoice
from app.web.templating import render
from tests.client_support import NOW, P1, P2, TODAY, Office, sale_data
from tests.test_client_invoices import credit, invoice, key, office, pay, ticket

__all__ = ["office"]
D = Decimal


def dec(n: int) -> date:
    return date(2026, 12, n)


def sell_on(w: Office, day: date, name: str, phone: str, pb: str, n: int, **kw: Any) -> int:
    data = sale_data(name, phone, pb=pb, tickets=(ticket(n),), **kw)
    sale = sales.create_sale(w.db, w.manager, data, day=day, now=NOW)
    w.db.commit()
    assert w.sweep() == 0
    return sale.sale.id


def paid_on(w: Office, client_id: int, amount: str, day: date) -> Any:
    written = ca.record_payment(
        w.db, w.manager, client_id, amount=amount, method="cash",
        received_by_user_id=w.manager.id, request_key=key(), paid_on=day.isoformat(), now=NOW,
    )  # fmt: skip
    w.db.commit()
    return written.row


# --- « Situation de client » ----------------------------------------------------------------------


def _history(w: Office) -> tuple[int, Any]:
    """Alpha (P1): credit 10 000 on 1 Dec, cash 3 000 on 3 Dec, 4 000 paid on 5 Dec. Alpha Bis
    (P2): credit 6 000 on 2 Dec, 2 000 paid on 6 Dec; merged into Alpha. Then 12 000 paid on
    8 Dec, 500 given back from the credit typed for 9 Dec (entered today: it counts today),
    credit 1 000 on 10 Dec, and the 2 000 of 6 Dec cancelled today (17 Dec)."""
    s1 = sell_on(w, dec(1), "Alpha Client", P1, "10000", 1)
    alpha = w.client_of(s1)
    assert alpha is not None
    sell_on(w, dec(3), "Alpha Client", P1, "3000", 2, payment_method="cash")
    paid_on(w, alpha.id, "4000", dec(5))
    s3 = sell_on(w, dec(2), "Autre Client", P2, "6000", 3)
    bis = w.client_of(s3)
    assert bis is not None and bis.id != alpha.id
    second = paid_on(w, bis.id, "2000", dec(6))
    clients.merge_clients(w.db, w.accountant, keep_id=alpha.id, merge_id=bis.id, now=NOW)
    w.db.commit()
    paid_on(w, alpha.id, "12000", dec(8))
    ca.request_refund(
        w.db, w.manager, alpha.id, amount="500", method="cash", reason="trop payé ici",
        request_key=key(), refunded_on=dec(9).isoformat(), now=NOW,
    )  # fmt: skip
    w.db.commit()
    sell_on(w, dec(10), "Alpha Client", P1, "1000", 4)
    ca.request_cancellation(
        w.db, w.manager, second.id, reason="paiement saisi deux fois", request_key=key(), now=NOW
    )
    w.db.commit()
    return alpha.id, second


def test_the_statement_agrees_with_the_account_across_merges_refunds_and_cancellations(
    office: Office,
) -> None:
    cid, second = _history(office)
    acc = ca.get_account(office.db, office.accountant, cid)
    assert acc.balance == D(1500)
    whole = cr.client_situation(office.db, office.accountant, cid, today=TODAY)
    s = whole.situation
    assert (s.start, s.end, s.opening, s.closing) == (dec(1), TODAY, D(0), acc.balance)
    by_day: dict[date, Decimal] = {}
    for m in s.movements:
        by_day[m.day] = m.balance
    assert by_day == {
        dec(1): D(10000), dec(2): D(16000), dec(3): D(16000), dec(5): D(12000),
        dec(6): D(10000), dec(8): D(-2000), dec(10): D(-1000), TODAY: D(1500),
    }  # fmt: skip  # the 500 typed for 9 Dec, entered today with no approval, counts today
    entries = cr.entries_of(acc)
    for n in range(1, 18):
        assert situation(entries, dec(1), dec(n)).closing == balance_at(entries, dec(n))
    mid = cr.client_situation(
        office.db, office.accountant, cid, start=dec(6), end=TODAY, today=TODAY
    ).situation
    assert (mid.opening, mid.closing) == (D(12000), D(1500))
    kinds = [(m.kind, m.ref) for m in mid.movements if m.kind != "sale"]
    assert (MOVE_PAYMENT, second.id) in kinds and (MOVE_CANCELLATION, second.id) in kinds
    assert any(k == MOVE_REFUND for k, _r in kinds)
    assert mid.opening + mid.debits - mid.credits == mid.closing


def test_a_period_in_the_future_or_upside_down_is_refused(office: Office) -> None:
    sale = office.swept("Alpha Client", P1)
    cid = office.client_of(sale).id  # type: ignore[union-attr]
    with pytest.raises(ClientAccountError, match="après aujourd'hui"):
        cr.client_situation(
            office.db, office.accountant, cid, end=TODAY + timedelta(days=1), today=TODAY
        )
    with pytest.raises(ClientAccountError, match="avant de commencer"):
        cr.client_situation(
            office.db, office.accountant, cid, start=dec(10), end=dec(9), today=TODAY
        )


def at(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 9, 0, tzinfo=UTC)


def test_a_refund_approved_later_is_dated_on_the_approval(office: Office) -> None:
    """The accountant gives 500 back from the credit on 5 Dec, the manager approves on 12 Dec:
    the statement of 1 to 10 Dec is the same printed before and after; the line is of 12 Dec.
    Cash given back at the counter is dated the same way."""
    s1 = sell_on(office, dec(1), "Alpha Client", P1, "1000", 41)
    cash = sell_on(office, dec(1), "Alpha Client", P1, "3000", 42, payment_method="cash")
    cid = _owner(office, s1)
    paid_on(office, cid, "3000", dec(2))
    office.edit(cash, credit("2800", ticket(42), payment_method="cash"))  # 200 may go back
    asked = ca.request_refund(
        office.db, office.accountant, cid, amount="500", method="cash", reason="trop payé ici",
        request_key=key(), refunded_on=dec(5).isoformat(), now=at(dec(5)),
    )  # fmt: skip
    counter = ca.request_refund(
        office.db, office.accountant, cid, amount="200", method="cash", reason="rendu au client",
        request_key=key(), refunded_on=dec(5).isoformat(), sale_id=cash, now=at(dec(5)),
    )  # fmt: skip
    office.db.commit()
    closed = {"start": dec(1), "end": dec(10)}
    before = cr.client_situation(office.db, office.accountant, cid, **closed, today=dec(10))
    for item in (asked, counter):
        ca.decide(
            office.db, office.manager, decision="approve", refund_id=item.row.id, now=at(dec(12))
        )
    office.db.commit()
    after = cr.client_situation(office.db, office.accountant, cid, **closed, today=TODAY)
    assert before.situation == after.situation and after.situation.closing == D(-2000)
    acc = ca.get_account(office.db, office.accountant, cid)
    assert acc.sale(cash).counter_refunds == ((dec(12), D(200)),)  # type: ignore[union-attr]
    whole = cr.client_situation(office.db, office.accountant, cid, today=TODAY).situation
    [refund] = [m for m in whole.movements if m.kind == MOVE_REFUND]
    assert refund.day == dec(12) and whole.closing == acc.balance == D(-1500)
    entries = cr.entries_of(acc)
    assert balance_at(entries, dec(11)) == D(-2000) and balance_at(entries, dec(12)) == D(-1500)


def test_a_refund_with_no_approval_typed_in_the_past_counts_on_the_day_it_was_entered(
    office: Office,
) -> None:
    """The manager enters on 12 Dec money given back « on 5 Dec » (no approval needed), from
    the credit and at the counter: the statement of 1 to 10 Dec printed on 10 Dec does not
    change; both lines are of 12 Dec, as a payment cancelled with no approval. The account
    itself still counts them on their typed day."""
    s1 = sell_on(office, dec(1), "Alpha Client", P1, "1000", 43)
    cash = sell_on(office, dec(1), "Alpha Client", P1, "3000", 44, payment_method="cash")
    cid = _owner(office, s1)
    paid_on(office, cid, "3000", dec(2))
    office.edit(cash, credit("2800", ticket(44), payment_method="cash"))  # 200 may go back
    closed = {"start": dec(1), "end": dec(10)}
    before = cr.client_situation(office.db, office.accountant, cid, **closed, today=dec(10))
    given = ca.request_refund(
        office.db, office.manager, cid, amount="500", method="cash", reason="trop payé ici",
        request_key=key(), refunded_on=dec(5).isoformat(), now=at(dec(12)),
    )  # fmt: skip
    ca.request_refund(
        office.db, office.manager, cid, amount="200", method="cash", reason="rendu au client",
        request_key=key(), refunded_on=dec(5).isoformat(), sale_id=cash, now=at(dec(12)),
    )  # fmt: skip
    office.db.commit()
    assert not given.row.needs_approval
    after = cr.client_situation(office.db, office.accountant, cid, **closed, today=TODAY)
    assert before.situation == after.situation and after.situation.closing == D(-2000)
    acc = ca.get_account(office.db, office.accountant, cid)
    assert acc.sale(cash).counter_refunds == ((dec(12), D(200)),)  # type: ignore[union-attr]
    refund = next(r for r in acc.refunds if r.row.id == given.row.id)
    assert refund.counted_on == dec(12) and refund.row.refunded_on == dec(5)
    whole = cr.client_situation(office.db, office.accountant, cid, today=TODAY).situation
    [line] = [m for m in whole.movements if m.kind == MOVE_REFUND]
    assert line.day == dec(12) and whole.closing == acc.balance == D(-1500)
    entries = cr.entries_of(acc)
    assert balance_at(entries, dec(11)) == D(-2000) and balance_at(entries, dec(12)) == D(-1500)


@pytest.mark.parametrize(
    ("start", "end"),
    [(None, date(2019, 12, 31)), (date(2019, 1, 1), date(2019, 6, 1)), (None, date(1, 1, 1))],
)
def test_a_period_before_the_floor_is_the_french_refusal(
    office: Office, start: date | None, end: date
) -> None:
    sale = office.swept("Alpha Client", P1)
    cid = office.client_of(sale).id  # type: ignore[union-attr]
    with pytest.raises(ClientAccountError, match="avant de commencer"):
        cr.client_situation(office.db, office.accountant, cid, start=start, end=end, today=TODAY)


def test_a_statement_is_capped_and_the_default_period_narrowed(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At most ``MAX_LINES`` lines (2 000): a period asked with more is refused in French; the
    default period then starts late enough to hold them, and says so."""
    assert cr.MAX_LINES == 2000
    monkeypatch.setattr(cr, "MAX_LINES", 3)
    sold = [sell_on(office, dec(n), "Alpha Client", P1, "1000", 50 + n) for n in range(1, 6)]
    cid = _owner(office, sold[0])
    with pytest.raises(ClientAccountError, match="période plus courte"):
        cr.client_situation(office.db, office.accountant, cid, start=dec(1), today=TODAY)
    found = cr.client_situation(office.db, office.accountant, cid, today=TODAY)
    s = found.situation
    assert found.narrowed and (s.start, len(s.movements)) == (dec(3), 3)
    assert s.opening == D(2000) and s.closing == D(5000)
    assert not cr.client_situation(
        office.db, office.accountant, cid, start=dec(4), today=TODAY
    ).narrowed


def test_a_provisional_sale_shows_no_ticket_on_what_the_client_receives(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="10000", tickets=(ticket(61, pax="SYNTH/ONE"),))
    b = office.swept("Alpha Client", P1, pb="5000", tickets=(ticket(62, pax="SYNTH/TWO"),))
    cid = _owner(office, a)
    seen = office.link(b).sale_version
    clients.detach_sale(office.db, office.manager, b, seen_version=seen, seen_client=cid, now=NOW)
    office.db.commit()
    found = cr.client_situation(office.db, office.accountant, cid, today=TODAY)
    assert found.situation.closing == D(15000)
    screen = {x.sale_id: x for x in cr.statement_lines(found) if x.move.kind == MOVE_SALE}
    assert screen[b].tickets and cr.NOTE_PROVISIONAL in screen[b].notes and not screen[b].to_check
    printed = {
        x.sale_id: x for x in cr.statement_lines(found, for_client=True) if x.move.kind == MOVE_SALE
    }
    assert printed[b].to_check and printed[b].tickets == () and printed[b].move.debit == D(5000)
    assert printed[a].tickets == screen[a].tickets and not printed[a].to_check
    page = render(
        "client_reports/situation_print.html", found=found,
        lines=cr.statement_lines(found, for_client=True), labels=ci.STATUS_LABELS, query="",
        block=ci._agency_block(office.db, office.agency_id),
    )  # fmt: skip
    assert "SYNTH/TWO" not in page and ticket(62).doc_number not in page
    assert "vente à vérifier" in page and "SYNTH/ONE" in page
    book = export.build_situation_xlsx(found, agency_name="Agence Test", currency="MRU")
    sheet = openpyxl.load_workbook(io.BytesIO(book)).active
    assert sheet is not None
    cells = [c.value for row in sheet.iter_rows() for c in row if c.value is not None]
    assert not any("SYNTH/TWO" in str(v) or ticket(62).doc_number in str(v) for v in cells)
    assert "vente à vérifier" in cells and any("SYNTH/ONE" in str(v) for v in cells)
    assert cr.RECOMPUTED_NOTE in cells and cr.RECOMPUTED_NOTE in html.unescape(page)


def test_an_agent_gets_neither_document(office: Office) -> None:
    sale = office.swept("Alpha Client", P1)
    cid = office.client_of(sale).id  # type: ignore[union-attr]
    with pytest.raises(AccountForbidden):
        cr.unpaid_invoices(office.db, office.staff)
    office.db.rollback()
    with pytest.raises(AccountForbidden):
        cr.client_situation(office.db, office.staff, cid)


# --- « Factures impayées » ------------------------------------------------------------------------


def _owner(w: Office, sale_id: int) -> int:
    client = w.client_of(sale_id)
    assert client is not None
    return client.id


def test_the_unpaid_list_uses_todays_figures_and_sets_to_cancel_apart(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="10000", tickets=(ticket(11),))
    b = office.swept("Alpha Client", P1, pb="5000", tickets=(ticket(12),))
    c = office.swept("Alpha Client", P1, pb="7000", tickets=(ticket(13),))
    d = office.swept("Alpha Client", P1, pb="4000", tickets=(ticket(14),))
    z = office.swept("Beta Client", P2, pb="3000", tickets=(ticket(15),))
    alpha, beta = _owner(office, a), _owner(office, z)
    i1 = invoice(office, alpha, a).row
    i2 = invoice(office, alpha, b).row
    i3 = invoice(office, alpha, c).row
    i4 = invoice(office, alpha, d).row
    i5 = invoice(office, beta, z).row
    pay(office, alpha, "2000")  # to the oldest: A
    office.edit(c, credit("6000", ticket(13)))  # printed 7 000: to cancel
    office.edit(d, credit("4000", ticket(14), payment_method="cash"))  # said paid
    pay(office, beta, "3000")  # Beta's invoice is paid
    later = TODAY + timedelta(days=20)
    found = cr.unpaid_invoices(office.db, office.accountant, today=later)
    assert [g.client.id for g in found.groups] == [alpha]
    [group] = found.groups
    rows = {r.invoice.id: r for r in group.rows}
    assert set(rows) == {i1.id, i2.id, i4.id}
    assert (rows[i1.id].paid, rows[i1.id].remaining) == (D(2000), D(8000))
    assert (rows[i2.id].paid, rows[i2.id].remaining) == (D(0), D(5000))
    assert rows[i4.id].said_paid and not rows[i1.id].said_paid
    assert {r.days_overdue for r in group.rows} == {5}
    assert (found.total, found.paid, found.remaining) == (D(19000), D(2000), D(17000))
    assert found.overdue == 3
    [(apart, client)] = found.apart
    assert apart.invoice.id == i3.id and apart.view.to_cancel and client.id == alpha
    assert i5.id not in {r.invoice.id for r in found.rows}
    early = cr.unpaid_invoices(office.db, office.accountant, today=TODAY)
    assert early.overdue == 0 and {r.days_overdue for r in early.rows} == {0}


def test_a_cancelled_invoice_is_gone_and_a_pending_one_is_apart(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="10000", tickets=(ticket(21),))
    b = office.swept("Alpha Client", P1, pb="5000", tickets=(ticket(22),))
    alpha = _owner(office, a)
    i1 = invoice(office, alpha, a).row
    i2 = invoice(office, alpha, b).row
    ci.request_credit_note(
        office.db, office.manager, i1.id, reason="facture fausse", request_key=key(), now=NOW
    )
    ci.request_credit_note(
        office.db, office.accountant, i2.id, reason="facture fausse", request_key=key(), now=NOW
    )
    office.db.commit()
    found = cr.unpaid_invoices(office.db, office.accountant, today=TODAY)
    assert found.groups == ()
    assert [r.invoice.id for r, _c in found.apart] == [i2.id]
    assert found.remaining == 0


def test_a_provisional_line_is_left_out_of_what_an_invoice_asks() -> None:
    inv = ClientInvoice(id=1, seq=1, number="FA2612-0001", client_id=1, total=D(900))
    inv.due_on = date(2026, 12, 1)
    view = ci.InvoiceView(inv, 1, None, None, (1, 2), D(0), D(900))
    totals = AccountTotals(
        lines=(
            Line(KIND_SALE, 1, date(2026, 11, 1), D(400), D(0), D(0), D(400)),
            Line(KIND_SALE, 2, date(2026, 11, 2), D(500), D(0), D(0), D(500), provisional=True),
        ),
        allocations=(),
    )
    row = cr.row_today(view, totals, date(2026, 12, 4))
    assert (row.remaining, row.provisional, row.days_overdue) == (D(400), 1, 3)


def _cells(book: bytes) -> list[list[Any]]:
    sheet = openpyxl.load_workbook(io.BytesIO(book)).active
    assert sheet is not None
    return [[c.value for c in row] for row in sheet.iter_rows()]


def _printed(found: cr.UnpaidList, office: Office) -> str:
    return html.unescape(
        render(
            "client_reports/unpaid_print.html",
            found=found,
            labels=ci.STATUS_LABELS,
            block=ci._agency_block(office.db, office.agency_id),
        )  # fmt: skip
    )


def test_a_price_raised_after_printing_is_flagged_on_every_unpaid_document(office: Office) -> None:
    """Printed 10 000 still to pay, the price then raised to 12 000 and 1 000 paid: 11 000
    remain today, more than the invoice asked. The row says so, and that the price changed;
    the totals keep today's figure."""
    a = office.swept("Alpha Client", P1, pb="10000", tickets=(ticket(71),))
    b = office.swept("Alpha Client", P1, pb="4000", tickets=(ticket(72),))
    alpha = _owner(office, a)
    raised = invoice(office, alpha, a).row
    plain = invoice(office, alpha, b).row
    pay(office, alpha, "1000", a)
    office.edit(a, credit("12000", ticket(71)))
    found = cr.unpaid_invoices(office.db, office.accountant, today=TODAY)
    rows = {r.invoice.id: r for r in found.rows}
    assert rows[raised.id].remaining == D(11000) and rows[raised.id].owes_more
    assert rows[raised.id].price_changed
    assert not rows[plain.id].owes_more and not rows[plain.id].price_changed
    assert rows[raised.id].notes == (cr.OWES_MORE, cr.PRICE_CHANGED)
    assert rows[plain.id].notes == ()
    assert found.remaining == D(15000)
    shown = _printed(found, office)
    assert shown.count("reste plus élevé que sur la facture") == 1
    assert shown.count("prix modifié") == 1 and "depuis la facture" not in shown
    book = _cells(export.build_unpaid_xlsx(found, agency_name="Agence Test", currency="MRU"))
    [row] = [r for r in book if r[2] == raised.number]
    assert row[7] == 11000 and row[9] == f"{cr.OWES_MORE} · {cr.PRICE_CHANGED}"
    assert next(r for r in book if r[2] == plain.number)[9] is None


def test_a_cancelled_payment_asks_more_than_printed_without_a_price_change(
    office: Office,
) -> None:
    """Printed after 4 000 paid (6 000 remaining), the payment then cancelled: 10 000 remain
    today. No price changed: the row says it asks more than the invoice, never « prix
    modifié »."""
    a = office.swept("Alpha Client", P1, pb="10000", tickets=(ticket(73),))
    alpha = _owner(office, a)
    paid = pay(office, alpha, "4000", a).row
    printed = invoice(office, alpha, a).row
    assert printed.remaining == D(6000)
    ca.request_cancellation(
        office.db, office.manager, paid.id, reason="paiement saisi deux fois", request_key=key(),
        now=NOW,
    )  # fmt: skip
    office.db.commit()
    found = cr.unpaid_invoices(office.db, office.accountant, today=TODAY)
    [row] = found.rows
    assert row.remaining == D(10000) and row.owes_more and not row.price_changed
    assert row.notes == (cr.OWES_MORE,)
    shown = _printed(found, office)
    assert "reste plus élevé que sur la facture" in shown and "prix modifié" not in shown
    book = _cells(export.build_unpaid_xlsx(found, agency_name="Agence Test", currency="MRU"))
    assert next(r for r in book if r[2] == printed.number)[9] == cr.OWES_MORE


def test_the_home_page_reads_no_invoice_lines_for_the_flags(office: Office) -> None:
    """``details=False`` (the home page, the chat): the same figures, no « prix modifié »
    looked for."""
    a = office.swept("Alpha Client", P1, pb="10000", tickets=(ticket(74),))
    alpha = _owner(office, a)
    invoice(office, alpha, a)
    office.edit(a, credit("12000", ticket(74)))
    full = cr.unpaid_invoices(office.db, office.accountant, today=TODAY)
    bare = cr.unpaid_invoices(office.db, office.accountant, today=TODAY, details=False)
    assert [r.remaining for r in bare.rows] == [r.remaining for r in full.rows] == [D(12000)]
    assert full.rows[0].price_changed and not bare.rows[0].price_changed
    assert bare.rows[0].owes_more


def test_a_row_says_when_provisional_lines_were_left_out() -> None:
    inv = ClientInvoice(id=1, seq=1, number="FA2612-0001", client_id=1, total=D(900))
    inv.due_on, inv.issued_on, inv.paid, inv.remaining = dec(1), dec(1), D(0), D(900)
    view = ci.InvoiceView(inv, 1, None, None, (1, 2, 3), D(0), D(900))
    totals = AccountTotals(
        lines=(
            Line(KIND_SALE, 1, date(2026, 11, 1), D(400), D(0), D(0), D(400)),
            Line(KIND_SALE, 2, date(2026, 11, 2), D(300), D(0), D(0), D(300), provisional=True),
            Line(KIND_SALE, 3, date(2026, 11, 2), D(200), D(0), D(0), D(200), provisional=True),
        ),
        allocations=(),
    )
    row = cr.row_today(view, totals, dec(4))
    assert row.notes == ("2 ventes en attente de vérification non comptées",)
    client = Client(id=1, name="Client Test", code="CU0001-1", phone=None)
    found = cr.UnpaidList((cr.UnpaidGroup(client, (row,)),), (), dec(4))
    shown = render(
        "client_reports/unpaid_print.html", found=found, labels=ci.STATUS_LABELS,
        block={"name": "Agence Test"},
    )  # fmt: skip
    assert "2 ventes en attente de vérification non comptées" in html.unescape(shown)
    book = _cells(export.build_unpaid_xlsx(found, agency_name="Agence Test", currency="MRU"))
    assert any(r[9] == "2 ventes en attente de vérification non comptées" for r in book)


def test_the_excel_statement_marks_each_invoices_status(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="10000", tickets=(ticket(81),))
    b = office.swept("Alpha Client", P1, pb="5000", tickets=(ticket(82),))
    c = office.swept("Alpha Client", P1, pb="3000", tickets=(ticket(83),))
    alpha = _owner(office, a)
    i1, i2, i3 = (invoice(office, alpha, sale).row for sale in (a, b, c))
    office.edit(b, credit("4000", ticket(82)))  # to cancel by a credit note
    ci.request_credit_note(
        office.db, office.accountant, i3.id, reason="facture fausse", request_key=key(), now=NOW
    )
    office.db.commit()
    found = cr.client_situation(office.db, office.accountant, alpha, today=TODAY)
    book = _cells(export.build_situation_xlsx(found, agency_name="Agence Test", currency="MRU"))
    head = next(i for i, r in enumerate(book) if r[0] == "Facture")
    assert book[head][:6] == ["Facture", "Date", "Échéance", "Total", "Reste aujourd'hui", "Statut"]
    status = {r[0]: r[5] for r in book[head + 1 :]}
    assert status == {
        i1.number: "Impayée",
        i2.number: "À annuler par un avoir",
        i3.number: "Annulation en attente du gérant",
    }


# --- the home page alerts -------------------------------------------------------------------------


def test_the_alerts_count_overdue_due_soon_to_cancel_and_waiting(office: Office) -> None:
    a = office.swept("Alpha Client", P1, pb="10000", tickets=(ticket(31),))
    b = office.swept("Alpha Client", P1, pb="5000", tickets=(ticket(32),))
    c = office.swept("Alpha Client", P1, pb="7000", tickets=(ticket(33),))
    alpha = _owner(office, a)
    assert client_alerts.client_alerts(office.db, office.accountant, TODAY) == (
        client_alerts.ClientAlerts(0, 0, 0, 0)
    )
    first, _b, _c = (invoice(office, alpha, sale).row for sale in (a, b, c))
    office.edit(c, credit("6000", ticket(33)))  # to cancel
    ci.request_credit_note(
        office.db, office.accountant, first.id, reason="facture fausse", request_key=key(), now=NOW
    )  # waits for the manager: apart, and counted as waiting
    office.db.commit()
    due = NOW.date() + timedelta(days=15)
    soon = client_alerts.client_alerts(office.db, office.manager, due - timedelta(days=2))
    late = client_alerts.client_alerts(office.db, office.manager, due + timedelta(days=1))
    assert soon is not None and late is not None
    assert (soon.overdue, soon.due_soon, soon.to_cancel, soon.waiting) == (0, 1, 1, 1)
    assert (late.overdue, late.due_soon, late.overdue_amount) == (1, 0, D(5000))
    assert client_alerts.client_alerts(office.db, office.staff, TODAY) is None


def test_the_alerts_read_only_the_accounts_of_clients_with_a_live_invoice(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client without an invoice, or whose only invoice is cancelled, is not read: the home
    page does not load the agency's whole client accounts. The counts are the same."""
    a = office.swept("Alpha Client", P1, pb="10000", tickets=(ticket(91),))
    z = office.swept("Beta Client", P2, pb="3000", tickets=(ticket(92),))
    office.swept("Gamma Client", "+22230000009", pb="2000", tickets=(ticket(93),))
    alpha, beta = _owner(office, a), _owner(office, z)
    invoice(office, alpha, a)
    gone = invoice(office, beta, z).row
    ci.request_credit_note(
        office.db, office.manager, gone.id, reason="facture fausse", request_key=key(), now=NOW
    )  # the manager's credit note counts: the invoice is cancelled
    office.db.commit()
    read: list[set[int | None]] = []
    real = ca._load

    def spy(db: Any, agency_id: int, members: Any) -> Any:
        loaded = real(db, agency_id, members)
        read.append({s.owner for s in loaded.sales})
        return loaded

    monkeypatch.setattr(ca, "_load", spy)
    late = client_alerts.client_alerts(office.db, office.manager, TODAY + timedelta(days=20))
    assert late is not None and (late.overdue, late.overdue_amount) == (1, D(10000))
    assert read == [{alpha}]


def test_a_broken_account_leaves_the_home_page_without_client_alerts(
    office: Office, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    office.swept("Alpha Client", P1, pb="10000", tickets=(ticket(94),))

    def failing(exc: Exception) -> Any:
        def run(*_a: Any, **_k: Any) -> Any:
            raise exc

        return run

    for exc in (ValueError("does not add up: Alpha Client"), ClientAccountError("Alpha Client")):
        monkeypatch.setattr(cr, "unpaid_invoices", failing(exc))
        with caplog.at_level(logging.ERROR):
            assert client_alerts.client_alerts(office.db, office.accountant, TODAY) is None
    records = [x for x in caplog.records if x.getMessage() == "client alerts failed"]
    assert [x.error for x in records] == ["ValueError", "ClientAccountError"]  # type: ignore[attr-defined]
    assert {x.agency_id for x in records} == {office.agency_id}  # type: ignore[attr-defined]
    assert "Alpha" not in caplog.text


def _counter_given(w: Office, client_id: int, sale_id: int, amount: str) -> None:
    ca.request_refund(
        w.db, w.manager, client_id, amount=amount, method="cash", reason="rendu au client",
        request_key=key(), sale_id=sale_id, now=NOW,
    )  # fmt: skip
    w.db.commit()


def _shop(w: Office) -> tuple[int, int]:
    """Alpha (with Alpha Bis merged into it), Beta and Gamma; invoices on Alpha and Beta; cash
    given back at the counter on a sale of Alpha Bis's (entered before the merge), of Alpha's
    and of Beta's; a payment on Alpha."""
    a = w.swept("Alpha Client", P1, pb="10000", tickets=(ticket(101),))
    bis_sale = w.swept("Autre Client", P2, pb="6000", tickets=(ticket(102),))
    bis_cash = w.swept("Autre Client", P2, pb="4000", payment_method="cash", tickets=(ticket(107),))
    cash = w.swept("Alpha Client", P1, pb="3000", payment_method="cash", tickets=(ticket(103),))
    b = w.swept("Beta Client", "+22230000011", pb="5000", tickets=(ticket(104),))
    b_cash = w.swept(
        "Beta Client", "+22230000011", pb="2000", payment_method="cash", tickets=(ticket(105),)
    )
    w.swept("Gamma Client", "+22230000012", pb="7000", tickets=(ticket(106),))
    alpha, bis, beta = _owner(w, a), _owner(w, bis_sale), _owner(w, b)
    w.edit(bis_cash, sale_data("Autre Client", P2, pb="3500", payment_method="cash",
                               tickets=(ticket(107),)))  # fmt: skip
    _counter_given(w, bis, bis_cash, "400")
    clients.merge_clients(w.db, w.accountant, keep_id=alpha, merge_id=bis, now=NOW)
    w.db.commit()
    invoice(w, alpha, a, bis_sale)
    invoice(w, beta, b)
    pay(w, alpha, "2000")
    w.edit(cash, credit("2500", ticket(103), payment_method="cash"))  # 500 may go back
    w.edit(b_cash, sale_data("Beta Client", "+22230000011", pb="1800", payment_method="cash",
                             tickets=(ticket(105),)))  # fmt: skip
    _counter_given(w, alpha, cash, "300")
    _counter_given(w, beta, b_cash, "200")
    return alpha, beta


def test_the_narrowed_load_reads_the_same_accounts_as_the_agency_wide_one(office: Office) -> None:
    alpha, beta = _shop(office)
    narrow_views, narrow = ci.agency_invoices(office.db, office.agency_id, live_only=True)
    wide_views, wide = ci.agency_invoices(office.db, office.agency_id)
    assert set(narrow) == {alpha, beta}
    for owner, totals in narrow.items():
        assert totals == wide[owner]
        assert totals == ca.get_account(office.db, office.accountant, owner).totals
    assert [v.invoice.id for v in narrow_views] == [v.invoice.id for v in wide_views if v.live]
    assert [(v.remaining_today, v.to_cancel) for v in narrow_views] == [
        (v.remaining_today, v.to_cancel) for v in wide_views if v.live
    ]
    given = sorted(
        s.counter_given for s in ca.get_account(office.db, office.accountant, alpha).sales
    )
    assert given[-2:] == [D(300), D(400)]


def test_the_home_page_sends_no_list_of_ids_that_grows_with_history(office: Office) -> None:
    """Postgres refuses more than 65 535 bound values in a statement: the home page's alerts
    send the same number of values whatever the number of sales, clients and invoices."""
    _shop(office)
    sizes: list[int] = []

    def count(_c: Any, _cur: Any, _stmt: Any, params: Any, _ctx: Any, _many: bool) -> None:
        sizes.append(len(params) if params else 0)

    engine = office.db.get_bind()
    event.listen(engine, "before_cursor_execute", count)
    try:
        assert client_alerts.client_alerts(office.db, office.manager, TODAY) is not None
        few = list(sizes)
        for n in range(6):
            phone = f"+2223100{n:04d}"
            more = [
                office.swept(
                    f"Client Num{n}", phone, pb="1000", tickets=(ticket(200 + 10 * n + k),)
                )
                for k in range(3)
            ]
            invoice(office, _owner(office, more[0]), *more)
        sizes.clear()
        assert client_alerts.client_alerts(office.db, office.manager, TODAY) is not None
        assert sizes == few
    finally:
        event.remove(engine, "before_cursor_execute", count)


def test_a_database_error_leaves_the_home_page_without_client_alerts(
    office: Office, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A statement the database refuses (on Postgres: too many bound values, a timeout): no
    client alerts, the failed transaction rolled back, the session still bound to the agency
    and usable; logged by the error's type and the agency's id only."""
    office.swept("Alpha Client", P1, pb="10000", tickets=(ticket(95),))
    real = cr.unpaid_invoices

    def failing(db: Any, actor: Any, **kw: Any) -> Any:
        real(db, actor, **kw)
        db.execute(text("SELECT nothing FROM no_such_table_alpha_client"))
        raise AssertionError("unreachable")  # pragma: no cover

    monkeypatch.setattr(cr, "unpaid_invoices", failing)
    bound = tenancy.bound_tenant(office.db)
    with caplog.at_level(logging.ERROR):
        assert client_alerts.client_alerts(office.db, office.accountant, TODAY) is None
    assert tenancy.bound_tenant(office.db) == bound == office.agency_id
    assert office.db.scalar(select(func.count(Client.id))) == 1  # the session works
    [record] = [x for x in caplog.records if x.getMessage() == "client alerts failed"]
    assert record.error in {"OperationalError", "ProgrammingError"}  # type: ignore[attr-defined]  # SQLite, Postgres
    assert record.agency_id == office.agency_id  # type: ignore[attr-defined]
    assert "Alpha" not in caplog.text and "no_such_table" not in caplog.text

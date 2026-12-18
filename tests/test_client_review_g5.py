"""G5, part B: the points the review of G4 left for later, through the real services (SQLite
locally, Postgres in CI). An invoice to cancel is never shown « Échue »; an invoice whose price
was lowered stays « À annuler par un avoir » even when a counter debt makes its sales ask as
much as it printed; the home page reads the clients with a live invoice once and passes them
on. Every name is invented."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select

from app import client_accounts as ca
from app import client_invoices as ci
from app import client_reports as cr
from app.client_ledger import KIND_SALE, AccountTotals, Line
from app.models import Client, ClientInvoice
from app.sql_ids import among
from app.web.templating import render
from tests.client_support import NOW, P1, P2, Office, sale_data
from tests.page_support import Env
from tests.test_client_account_pages import accountant, client_named
from tests.test_client_invoice_pages import _change, create
from tests.test_client_invoices import credit, invoice, office, ticket
from tests.test_client_pages import env, store  # noqa: F401
from tests.test_query_counts import statements

__all__ = ["env", "office"]
D = Decimal


def _view(w: Office, client_id: int, invoice_id: int) -> tuple[ci.InvoiceView, ca.ClientAccount]:
    acc = ca.get_account(w.db, w.accountant, client_id)
    found = next(v for v in ci.invoices_of(w.db, w.accountant, acc) if v.invoice.id == invoice_id)
    return found, acc


# --- B4: « À annuler par un avoir » wins over « Échue » -------------------------------------------


def test_an_invoice_to_cancel_is_never_shown_overdue(office: Office) -> None:
    sale = office.swept("Alpha Client", P1, pb="10000", tickets=(ticket(501),))
    cid = office.client_of(sale).id  # type: ignore[union-attr]
    inv = invoice(office, cid, sale).row
    late = inv.due_on + timedelta(days=5)
    before, acc = _view(office, cid, inv.id)
    assert before.overdue(late) and cr.row_today(before, acc.totals, late).days_overdue == 5
    office.edit(sale, credit("6000", ticket(501)))  # price lowered: to cancel
    v, acc = _view(office, cid, inv.id)
    assert v.to_cancel and v.status == ci.STATUS_TO_CANCEL
    assert not v.overdue(late)
    assert cr.row_today(v, acc.totals, late).days_overdue == 0  # the Excel « Retard » column
    shown = render(
        "client_reports/situation_print.html",
        found=cr.client_situation(office.db, office.accountant, cid, today=late),
        lines=[], labels=ci.STATUS_LABELS, query="", block={"name": "Agence"},
    )  # fmt: skip
    assert "À annuler par un avoir" in shown and "Échue" not in shown


def test_a_pending_cancellation_is_not_shown_overdue_either(office: Office) -> None:
    sale = office.swept("Alpha Client", P1, pb="10000", tickets=(ticket(502),))
    cid = office.client_of(sale).id  # type: ignore[union-attr]
    inv = invoice(office, cid, sale).row
    ci.request_credit_note(
        office.db, office.accountant, inv.id, reason="facture fausse", request_key="k" * 24,
        now=NOW,
    )  # fmt: skip
    office.db.commit()
    v, _acc = _view(office, cid, inv.id)
    assert v.status == ci.STATUS_CANCEL_PENDING
    assert not v.overdue(inv.due_on + timedelta(days=5))


# --- B5: a price lowered while a counter debt exists ----------------------------------------------


def _invoice(total: str) -> ClientInvoice:
    inv = ClientInvoice(id=1, seq=1, number="FA2612-0001", client_id=1, total=D(total))
    inv.due_on = date(2026, 12, 1)
    return inv


def test_a_price_lowered_is_to_cancel_even_when_a_counter_debt_fills_the_gap() -> None:
    """Printed 10 000, paid 10 000; then 4 000 of cash given back at the counter beyond what
    the sale allows (a counter debt, on the sale's line) and the P.B lowered to 6 000. The
    line asks 6 000 + 4 000 = 10 000, all paid: before G5 the invoice said « Payée », a
    document asking 10 000 for a ticket now sold 6 000. The counter debt is not a ticket's
    price (G3): the invoice is to cancel."""
    line = Line(
        KIND_SALE, 1, date(2026, 11, 1), D(6000), D(0), D(10000), D(0), counter_owed=D(4000)
    )
    totals = AccountTotals(lines=(line,), allocations=())
    paid, remaining, to_cancel = ci._today(_invoice("10000"), (1,), totals)
    assert (paid, remaining) == (D(10000), D(0))
    assert to_cancel


def test_a_counter_debt_alone_still_never_makes_an_invoice_to_cancel() -> None:
    """The price unchanged (10 000) and a counter debt on top: asks more, never less."""
    line = Line(
        KIND_SALE, 1, date(2026, 11, 1), D(10000), D(0), D(3000), D(11000), counter_owed=D(4000)
    )
    totals = AccountTotals(lines=(line,), allocations=())
    assert ci._today(_invoice("10000"), (1,), totals) == (D(3000), D(11000), False)


# --- B1: the home page reads the clients with a live invoice once ---------------------------------


def test_among_sends_one_bound_value_whatever_the_number_of_ids(office: Office) -> None:
    office.swept("Alpha Client", P1, pb="1000", tickets=(ticket(511),))
    office.swept("Beta Client", P2, pb="1000", tickets=(ticket(512),))
    ids = [c.id for c in office.clients()]
    wanted = select(Client.id).where(
        Client.agency_id == office.agency_id, among(Client.id, [*ids, *range(10**6, 10**6 + 5000)])
    )
    assert sorted(office.db.scalars(wanted)) == sorted(ids)
    compiled = wanted.compile(office.db.get_bind())
    assert len(compiled.params) == 2  # the agency and the ids
    none = select(Client.id).where(Client.agency_id == office.agency_id, among(Client.id, []))
    assert list(office.db.scalars(none)) == []


def _live_reads(found: list[str]) -> int:
    """How many times the home page's statements read the credit notes: the selection of the
    live invoices and of their clients is built on them (before G5: about 45 times)."""
    return sum(s.count("FROM client_credit_notes") for s in found)


def test_the_home_page_statements_do_not_grow_with_the_clients(env: Env) -> None:
    store(env, sale_data("Phi Un", P1, pb="1000"), sale_data("Chi Un", P2, pb="2000"))
    with accountant(env) as c:
        c.get("/clients")
        create(c, client_named(env, "Phi Un"))
        few = statements(env, c, "/")
        store(env, *(sale_data(f"Nom {n}", f"+2223200{n:04d}", pb="700") for n in range(5)))
        store(env, *(sale_data(f"Sans Facture {n}", pb="300") for n in range(4)))
        c.get("/clients")
        for name in ["Chi Un", "Nom 0", "Nom 1", "Nom 2", "Nom 3", "Nom 4"]:
            create(c, client_named(env, name))
        [sale] = store(env, sale_data("Nom 4", "+22232000004", pb="900"))
        _change(env, sale)  # a voided sale of a client with an invoice
        many = statements(env, c, "/")
    assert len(many) == len(few)
    # the live invoices and their clients are selected once, in the first statement, then
    # passed on as one value: not recomputed in each of the accounts' statements (the second
    # read is the credit notes themselves, ``client_invoices._credit_notes``)
    assert _live_reads(many) == _live_reads(few) == 2

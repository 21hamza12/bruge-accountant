"""Client opening balances, the application side (phase G6, decision 32): through the real
services, on the database of the run (SQLite locally, Postgres in CI). Every name is invented."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from app import client_accounts as ca
from app import client_invoices as ci
from app import client_openings as co
from app import client_reminders, client_reports, clients
from app.client_accounts import (
    AccountConflict,
    AccountForbidden,
    AccountNotFound,
    ClientAccountError,
    StaleRequestKey,
)
from app.client_ledger import KIND_OPENING
from app.db import make_engine, make_session_factory
from app.models import AuditEvent, ClientOpeningBalance
from tests.client_support import NOW, P1, P2, Office
from tests.conftest import migrate

D = Decimal
JAN = "2026-01-01"


@pytest.fixture
def office(db_url: str) -> Any:
    migrate(db_url)
    engine = make_engine(db_url)
    with make_session_factory(engine)() as s:
        yield Office(s)
    engine.dispose()


def key() -> str:
    return secrets.token_urlsafe(24)


def enter(w: Office, client_id: int, amount: str = "45 000", *, who: Any = None, **kw: Any) -> Any:
    written = co.enter_opening(
        w.db, who or w.accountant, client_id, amount=amount, as_of=kw.pop("as_of", JAN),
        request_key=kw.pop("request_key", key()), now=NOW, **kw,
    )  # fmt: skip
    w.db.commit()
    return written


def decide(w: Office, opening_id: int, decision: str = "approve", **kw: Any) -> Any:
    written = co.decide_opening(
        w.db, kw.pop("who", w.manager), opening_id, decision=decision, now=NOW, **kw
    )
    w.db.commit()
    return written


def cancel(w: Office, opening_id: int, reason: str = "saisi par erreur", **kw: Any) -> Any:
    written = co.cancel_opening(
        w.db, kw.pop("who", w.manager), opening_id, reason=reason, now=NOW, **kw
    )
    w.db.commit()
    return written


def account(w: Office, client_id: int) -> ca.ClientAccount:
    return ca.get_account(w.db, w.accountant, client_id)


def pay(w: Office, client_id: int, amount: str, *, at: Any = NOW) -> None:
    ca.record_payment(
        w.db, w.accountant, client_id, amount=amount, method="cash",
        received_by_user_id=w.accountant.id, request_key=key(), now=at,
    )  # fmt: skip
    w.db.commit()


def a_client(w: Office, name: str = "Alpha Client", phone: str = P1, pb: str = "10000") -> int:
    return w.found(name, phone, pb=pb).id


# --- who ----------------------------------------------------------------------------------------


def test_the_accountants_opening_waits_and_counts_once_approved(office: Office) -> None:
    client = a_client(office)
    written = enter(office, client)
    row = written.row
    assert written.created and row.needs_approval and row.amount == D("45000.00")
    acc = account(office, client)
    assert acc.balance == D("10000.00")  # waiting: counts for nothing
    assert acc.live_opening is not None and acc.live_opening.state == ca.STATE_PENDING
    assert acc.waiting_count == 1
    decide(office, row.id)
    acc = account(office, client)
    assert acc.live_opening is not None and acc.live_opening.state == ca.STATE_COUNTED
    assert acc.balance == D("55000.00")
    line = acc.totals.line(KIND_OPENING, row.id)
    assert line is not None and line.day == date(2026, 1, 1) and line.remaining == D("45000")


def test_the_managers_own_opening_counts_at_once(office: Office) -> None:
    client = a_client(office)
    written = enter(office, client, "1 500,50", who=office.manager)
    assert not written.row.needs_approval
    assert account(office, client).balance == D("11500.50")
    with pytest.raises(AccountConflict):  # nothing to decide
        decide(office, written.row.id)


def test_an_agent_sees_and_enters_nothing(office: Office) -> None:
    client = a_client(office)
    with pytest.raises(AccountForbidden):
        enter(office, client, who=office.staff)
    row = enter(office, client).row
    for call in (
        lambda: decide(office, row.id, who=office.staff),
        lambda: cancel(office, row.id, who=office.staff),
        lambda: co.waiting_openings(office.db, office.staff),
    ):
        with pytest.raises(AccountForbidden):
            call()
        office.db.rollback()


def test_only_the_manager_decides_and_cancels(office: Office) -> None:
    client = a_client(office)
    row = enter(office, client).row
    with pytest.raises(AccountForbidden):
        decide(office, row.id, who=office.accountant)
    office.db.rollback()
    decide(office, row.id)
    with pytest.raises(AccountForbidden):
        cancel(office, row.id, who=office.accountant)
    office.db.rollback()
    refused = office.db.scalars(
        select(AuditEvent.event_type).where(AuditEvent.agency_id == office.agency_id)
    ).all()
    assert "permission_denied" in refused


def test_a_refusal_says_why_and_counts_nothing(office: Office) -> None:
    client = a_client(office)
    row = enter(office, client).row
    with pytest.raises(ClientAccountError):
        decide(office, row.id, "reject")  # no reason
    office.db.rollback()
    decide(office, row.id, "reject", note="montant non vérifié")
    acc = account(office, client)
    assert acc.balance == D("10000.00") and acc.live_opening is None
    assert acc.openings[0].state == ca.STATE_REJECTED
    with pytest.raises(AccountConflict):  # decided once
        decide(office, row.id, "approve")
    office.db.rollback()
    assert decide(office, row.id, "reject", note="montant non vérifié").created is False
    with pytest.raises(AccountConflict):  # a refused one is not cancelled
        cancel(office, row.id)
    office.db.rollback()
    enter(office, client, "40000")  # refused: another may be entered


# --- rules --------------------------------------------------------------------------------------


def test_one_live_opening_per_client(office: Office) -> None:
    client = a_client(office)
    first = enter(office, client).row
    with pytest.raises(AccountConflict, match="en attente du gérant"):
        enter(office, client, "1000")
    office.db.rollback()
    decide(office, first.id)
    with pytest.raises(AccountConflict, match="compte dans le solde"):
        enter(office, client, "1000", who=office.manager)
    office.db.rollback()
    with pytest.raises(AccountConflict):  # a pending one is refused, not cancelled
        cancel(office, enter_other(office).row.id)
    office.db.rollback()
    cancel(office, first.id)
    assert account(office, client).balance == D("10000.00")
    enter(office, client, "44000", who=office.manager)
    assert account(office, client).balance == D("54000.00")


def enter_other(w: Office) -> Any:
    return enter(w, a_client(w, "Beta Client", P2))


@pytest.mark.parametrize(
    ("amount", "as_of"),
    [
        ("0", JAN),
        ("-5", JAN),
        ("abc", JAN),
        ("1000", ""),
        ("1000", "2019-12-31"),
        ("1000", (NOW.date() + timedelta(days=1)).isoformat()),
        ("1000", "01/01/2026"),
    ],
)
def test_amount_and_date_are_checked(office: Office, amount: str, as_of: str) -> None:
    client = a_client(office)
    with pytest.raises(ClientAccountError):
        enter(office, client, amount, as_of=as_of)


def test_today_is_a_valid_day_and_the_note_is_cleaned(office: Office) -> None:
    client = a_client(office)
    row = enter(
        office, client, as_of=NOW.date().isoformat(), confirmed=True, note="  reste  de‮ 2025 "
    ).row
    assert row.as_of == NOW.date() and row.note == "reste de 2025"
    with pytest.raises(ClientAccountError):
        enter(office, a_client(office, "Beta Client", P2), note="x" * 201)


def test_a_double_submit_creates_one(office: Office) -> None:
    client = a_client(office)
    same = key()
    first = enter(office, client, request_key=same)
    again = enter(office, client, request_key=same)
    assert first.created and not again.created and again.row.id == first.row.id
    with pytest.raises(StaleRequestKey):
        enter(office, client, "1000", request_key=same)
    office.db.rollback()
    rows = office.db.scalars(select(ClientOpeningBalance.id)).all()
    assert len(rows) == 1


def test_a_merged_client_is_refused_and_both_openings_count_on_the_kept_one(
    office: Office,
) -> None:
    keep = a_client(office)
    other = a_client(office, "Beta Client", P2, pb="2000")
    enter(office, keep, "45000", who=office.manager)
    enter(office, other, "5000", who=office.manager)
    clients.merge_clients(office.db, office.accountant, keep_id=keep, merge_id=other, now=NOW)
    office.db.commit()
    code = office.client(keep).code
    with pytest.raises(AccountConflict, match=code):
        enter(office, other, "1000")
    office.db.rollback()
    acc = account(office, keep)
    assert acc.balance == D("62000.00")  # 10 000 + 2 000 + 45 000 + 5 000: nothing lost
    with pytest.raises(AccountConflict):  # the kept client has a live one already
        enter(office, keep, "1000")


def test_another_agencys_opening_is_not_found(office: Office) -> None:
    client = a_client(office)
    # Read the id now: once the other agency's user has bound the session, Postgres hides the row
    # from a reload (row-level security), so the id could not be read back later.
    opening_id = enter(office, client).row.id
    other = Office(office.db, "agence-h", 2)
    calls: tuple[Callable[[], object], ...] = (
        lambda: decide(office, opening_id, who=other.manager),
        lambda: cancel(office, opening_id, who=other.manager),
        lambda: enter(office, client, who=other.accountant),
    )
    for call in calls:
        with pytest.raises(AccountNotFound):
            call()
        office.db.rollback()
    with pytest.raises(AccountNotFound):  # an opening of another client of the agency
        co.get_opening(office.db, office.agency_id, opening_id, client_id=client + 1000)


# --- money --------------------------------------------------------------------------------------


def test_payments_settle_the_opening_balance_first(office: Office) -> None:
    client = a_client(office)
    opening = enter(office, client, "45000", who=office.manager).row
    pay(office, client, "50000", at=NOW + timedelta(minutes=1))  # recorded after it counted
    acc = account(office, client)
    line = acc.totals.line(KIND_OPENING, opening.id)
    assert line is not None and line.remaining == 0 and line.paid == D("45000")
    assert acc.balance == D("5000.00") and acc.opening_owed == 0
    sale_line = acc.totals.lines[-1]
    assert sale_line.remaining == D("5000")


def test_the_statement_starts_with_the_opening_and_carries_it_forward(office: Office) -> None:
    client = a_client(office)
    opening = enter(office, client, "45000", note="reste ancien logiciel", who=office.manager).row
    page = client_reports.client_situation(office.db, office.accountant, client)
    lines = client_reports.statement_lines(page)
    assert lines[0].label == "Solde d'ouverture au 1 janvier 2026"
    assert lines[0].move.debit == D("45000") and lines[0].reference == "reste ancien logiciel"
    assert page.situation.opening == 0 and page.situation.closing == D("55000.00")
    printed = client_reports.statement_lines(page, for_client=True)
    assert printed[0].reference == ""  # the note is internal
    # dated on the day it started to count (its entry by the manager), never before: a period
    # that ended before does not change; one starting after carries it
    past = client_reports.client_situation(
        office.db, office.accountant, client, start=date(2026, 1, 1), end=date(2026, 6, 30)
    )
    assert past.situation.closing == 0 and past.situation.movements == ()
    assert lines[0].move.day == NOW.date()
    later = client_reports.client_situation(
        office.db, office.accountant, client, start=NOW.date() + timedelta(days=1)
    )
    assert later.situation.opening == D("55000.00")  # carried forward, not a line again
    assert all(m.kind != "opening" for m in later.situation.movements)
    assert later.situation.closing == D("55000.00")
    cancel(office, opening.id, who=office.manager)
    after = client_reports.client_situation(office.db, office.accountant, client)
    kinds = [m.kind for m in after.situation.movements]
    assert kinds[0] == "opening" and kinds[-1] == "opening_cancelled"
    assert after.situation.closing == D("10000.00") == account(office, client).balance


def test_the_reminder_and_the_unpaid_list_include_it_outside_the_invoices(office: Office) -> None:
    client = a_client(office)
    enter(office, client, "45000", who=office.manager)
    acc = account(office, client)
    sale = acc.sales[0].sale_id
    ci.create_invoice(office.db, office.accountant, client, sale_ids=[sale], request_key=key())
    office.db.commit()
    reminder = client_reminders.prepare_reminder(office.db, office.accountant, client)
    assert reminder.total == D("10000") and reminder.outside == D("45000")
    assert reminder.opening == D("45000")
    assert "ouverture" not in reminder.text
    unpaid = client_reports.unpaid_invoices(office.db, office.accountant)
    assert unpaid.remaining == D("10000")
    openings = co.opening_debts(office.db, office.accountant)
    assert [(o.client.id, o.remaining) for o in openings.rows] == [(client, D("45000"))]
    assert openings.total == D("45000")


def test_it_is_in_the_account_list(office: Office) -> None:
    client = a_client(office)
    pay(office, client, "10000")
    enter(office, client, "3000", who=office.manager)
    found = ca.account_list(office.db, office.accountant)
    row = next(r for r in found.rows if r.client.id == client)
    # the payment recorded before the opening balance counted keeps paying the sale: what is
    # left unpaid is the opening balance
    assert row.balance == D("3000.00") and row.oldest_unpaid == date(2026, 1, 1)
    assert account(office, client).opening_owed == D("3000")


def test_the_chat_balance_and_statement_include_it(office: Office) -> None:
    from app.chat.tools import ChatContext, run_tool

    client = a_client(office)
    enter(office, client, "45000", who=office.manager)
    chat = ChatContext(office.db, office.accountant, NOW)
    balance = run_tool(chat, "client_balance", {"client": "alpha client"})
    assert balance.data["balance"] == "55000.00"
    assert balance.data["oldest_unpaid"] == "2026-01-01"
    statement = run_tool(chat, "client_statement", {"client": "alpha client"})
    assert statement.data["closing"] == "55000.00" and statement.data["debits"] == "55000.00"


def test_the_waiting_count_on_the_home_page_includes_it(office: Office) -> None:
    from app.client_alerts import waiting_count

    client = a_client(office)
    assert waiting_count(office.db, office.agency_id) == 0
    row = enter(office, client).row
    assert waiting_count(office.db, office.agency_id) == 1
    decide(office, row.id)
    assert waiting_count(office.db, office.agency_id) == 0

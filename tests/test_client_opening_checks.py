"""The smaller checks of the opening balances (G6 fix round): a waiting opening balance holds
the credit back, sales already in the application are not counted twice without a
confirmation, the request key is its author's, and an approval's note may be short. Every
name is invented."""

from __future__ import annotations

import re
import secrets
from typing import Any

import pytest

from app import client_accounts as ca
from app import client_openings as co
from app.client_accounts import ClientAccountError
from app.db import make_engine, make_session_factory
from app.models import ClientOpeningBalance
from tests.client_support import NOW, P1, P2, Office, sale_data
from tests.conftest import migrate
from tests.page_support import Env
from tests.test_client_account_pages import client_named, text
from tests.test_client_pages import env, rows, store  # noqa: F401
from tests.web_support import T0, csrf_for

__all__ = ["env"]

TODAY = NOW.date().isoformat()


@pytest.fixture
def office(db_url: str) -> Any:
    migrate(db_url)
    engine = make_engine(db_url)
    with make_session_factory(engine)() as s:
        yield Office(s)
    engine.dispose()


def key() -> str:
    return secrets.token_urlsafe(24)


def enter(w: Office, client_id: int, amount: str = "700", *, who: Any = None, **kw: Any) -> Any:
    written = co.enter_opening(
        w.db, who or w.accountant, client_id, amount=amount, as_of=kw.pop("as_of", "2026-01-01"),
        request_key=kw.pop("request_key", key()), now=NOW, **kw,
    )  # fmt: skip
    w.db.commit()
    return written


def test_a_waiting_opening_balance_holds_the_credit_back(office: Office) -> None:
    client = office.found("Alpha Client", P1, pb="10000").id
    ca.record_payment(
        office.db, office.accountant, client, amount="10500", method="cash",
        received_by_user_id=office.accountant.id, request_key=key(), now=NOW,
    )  # fmt: skip
    office.db.commit()
    assert ca.get_account(office.db, office.accountant, client).available_credit == 500
    enter(office, client, "700")  # the accountant's: waits for the manager
    acc = ca.get_account(office.db, office.accountant, client)
    assert acc.totals.credit == 500 and acc.pending_openings == 700
    assert acc.available_credit == 0
    with pytest.raises(ClientAccountError):
        ca.request_refund(
            office.db, office.manager, client, amount="100", method="cash",
            reason="trop payé ici", request_key=key(), now=NOW,
        )  # fmt: skip
    office.db.rollback()


def test_sales_already_in_the_application_ask_for_a_confirmation(office: Office) -> None:
    client = office.found("Alpha Client", P1, pb="10000").id  # sold on NOW's day
    with pytest.raises(co.SalesBefore) as found:
        enter(office, client, "5000", as_of=TODAY)
    office.db.rollback()
    message = str(found.value)
    assert "ne les comptez pas deux fois" in message and "1 vente(s)" in message
    assert "10 000" in message or "10 000" in message
    assert office.db.query(ClientOpeningBalance).count() == 0
    written = enter(office, client, "5000", as_of=TODAY, confirmed=True)
    assert written.created
    other = office.found("Beta Client", P2, pb="2000").id
    assert enter(office, other, "100", as_of="2026-01-01").created  # nothing sold before


def test_the_request_key_belongs_to_its_author(office: Office) -> None:
    one = office.found("Alpha Client", P1).id
    two = office.found("Beta Client", P2).id
    k = key()
    first = enter(office, one, "700", request_key=k)
    again = enter(office, one, "700", request_key=k)
    assert first.created and not again.created and again.row.id == first.row.id
    theirs = enter(office, two, "900", request_key=k, who=office.manager)  # another author
    assert theirs.created and theirs.row.id != first.row.id
    with pytest.raises(ca.StaleRequestKey):  # the same author, other values
        enter(office, one, "800", request_key=k)
    office.db.rollback()


@pytest.mark.parametrize("note", ["", "ok", "  vu  "])
def test_an_approval_may_have_a_short_note(office: Office, note: str) -> None:
    client = office.found("Alpha Client", P1).id
    opening = enter(office, client).row
    decided = co.decide_opening(
        office.db, office.manager, opening.id, decision="approve", note=note, now=NOW
    )
    office.db.commit()
    assert decided.created and decided.row.note == (" ".join(note.split()) or None)


def test_a_refusal_still_needs_a_reason(office: Office) -> None:
    client = office.found("Alpha Client", P1).id
    opening = enter(office, client).row
    for note in ("", "non"):
        with pytest.raises(ClientAccountError):
            co.decide_opening(
                office.db, office.manager, opening.id, decision="reject", note=note, now=NOW
            )
        office.db.rollback()


# --- the page: the confirmation tick ------------------------------------------------------------


def _opening_key(page: str) -> str:
    form = re.search(r'action="/client-accounts/\d+/opening">(.*?)</form>', page, re.S)
    assert form is not None
    found = re.search(r'name="request_key" value="([^"]*)"', form.group(1))
    assert found is not None
    return found.group(1)


def test_the_form_warns_about_sales_before_and_saves_once_ticked(env: Env) -> None:
    store(env, sale_data("Omega Un", P1, pb="10000"))
    with env.manager_a() as m:
        m.get("/clients")
        omega = client_named(env, "Omega Un")
        data = {
            "csrf_token": csrf_for(m, "/clients"),
            "request_key": _opening_key(m.get(f"/client-accounts/{omega}").text),
            "amount": "45 000", "as_of": T0.date().isoformat(),  # the day it was sold
        }  # fmt: skip
        warned = m.post(f"/client-accounts/{omega}/opening", data=data, follow_redirects=False)
        assert warned.status_code == 400
        shown = text(warned)
        assert "ne les comptez pas deux fois" in shown and 'name="confirm_sales"' in warned.text
        assert rows(env, ClientOpeningBalance) == []
        done = m.post(
            f"/client-accounts/{omega}/opening", data={**data, "confirm_sales": "1"},
            follow_redirects=False,
        )  # fmt: skip
        assert done.status_code == 303 and done.headers["location"].endswith("fait=ouverture")
    assert len(rows(env, ClientOpeningBalance)) == 1


# --- the moment stamped is read once the clients lock is held ----------------------------------


def test_the_moment_stamped_is_read_after_the_lock(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A payment, an opening balance, its decision and its cancellation waiting behind another
    writer carry the moment the lock was held, never the moment the request came in: so an
    approval can never carry a time before a payment written while it waited."""
    from datetime import datetime, timedelta

    from app import client_links

    client = office.found("Alpha Client", P1, pb="10000").id
    clock = {"now": NOW}
    real = client_links.lock_clients

    def waited(db: Any, agency_id: int, **kw: Any) -> bool:
        clock["now"] += timedelta(minutes=5)  # somebody else held it for 5 minutes
        return real(db, agency_id, **kw)

    def read() -> datetime:
        return clock["now"]

    monkeypatch.setattr(client_links, "lock_clients", waited)
    paid = ca.record_payment(
        office.db, office.accountant, client, amount="1000", method="cash",
        received_by_user_id=office.accountant.id, request_key=key(), clock=read,
    )  # fmt: skip
    assert paid.row.created_at == NOW + timedelta(minutes=5)
    office.db.commit()
    entered = co.enter_opening(
        office.db, office.accountant, client, amount="700", as_of="2026-01-01",
        request_key=key(), clock=read, confirmed=True,
    )  # fmt: skip
    assert entered.row.created_at == NOW + timedelta(minutes=10)
    office.db.commit()
    decided = co.decide_opening(
        office.db, office.manager, entered.row.id, decision="approve", clock=read
    )
    assert decided.row.created_at == NOW + timedelta(minutes=15)
    office.db.commit()
    cancelled = co.cancel_opening(
        office.db, office.manager, entered.row.id, reason="saisi par erreur", clock=read
    )
    assert cancelled.row.created_at == NOW + timedelta(minutes=20)
    office.db.commit()
    # a fixed ``now`` stays the one moment of everything
    fixed = ca.record_payment(
        office.db, office.accountant, client, amount="1000", method="cash",
        received_by_user_id=office.accountant.id, request_key=key(), now=NOW, clock=read,
    )  # fmt: skip
    assert fixed.row.created_at == NOW
    office.db.commit()

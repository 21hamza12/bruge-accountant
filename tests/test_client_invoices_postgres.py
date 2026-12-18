"""Client invoices on a real Postgres server, as the application role, under FORCE row-level
security. Skipped without a server: these run in CI. What SQLite cannot show: two people
invoicing the same sale at once, six invoices numbered at once, a double click racing itself, a
sale saved while an invoice is being created, a move waiting for an invoice, and the
append-only triggers against the application role."""

from __future__ import annotations

import secrets
import threading
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app import client_invoices as ci
from app import client_links, clients, sales
from app.client_accounts import AccountConflict
from app.db import make_engine, make_session_factory
from app.models import ClientCreditNote, ClientInvoice, ClientInvoiceSale
from tests.client_support import NOW, P1, P2, Office, sale_data
from tests.conftest import RlsDatabase
from tests.test_client_accounts_postgres import WAIT_S, _client, _refused, _run, _session, _user
from tests.test_clients_postgres import _wait_for_a_blocked_lock

SALES = 6


@pytest.fixture
def agency(rls_db: RlsDatabase) -> int:
    engine = make_engine(rls_db.owner_url)
    try:
        with make_session_factory(engine)() as s:
            office = Office(s)
            for n in range(SALES):
                office.swept("Alpha Compte", P1, pb=str(1000 * (n + 1)))
            office.swept("Beta Compte", P2)
            return office.agency_id
    finally:
        engine.dispose()


@pytest.fixture
def app_engine(rls_db: RlsDatabase, agency: int) -> Iterator[Engine]:
    engine = make_engine(rls_db.app_url)
    yield engine
    engine.dispose()


def _alpha_sales(s: Session) -> list[int]:
    acc = ci.new_invoice(s, _user(s, "accountant"), _client(s, "Alpha Compte"))
    return [c.sale.sale_id for c in acc.ok]


def _invoice(engine: Engine, agency: int, key: str, *sale_ids: int) -> None:
    with _session(engine, agency) as s:
        ci.create_invoice(
            s, _user(s, "accountant"), _client(s, "Alpha Compte"), sale_ids=sale_ids,
            request_key=key, now=NOW,
        )  # fmt: skip
        s.commit()


def test_the_whole_invoice_as_the_application_role(agency: int, app_engine: Engine) -> None:
    with _session(app_engine, agency) as s:
        accountant, manager = _user(s, "accountant"), _user(s, "manager")
        alpha = _client(s, "Alpha Compte")
        picked = _alpha_sales(s)[:2]
        written = ci.create_invoice(
            s, accountant, alpha, sale_ids=picked, request_key=secrets.token_urlsafe(24), now=NOW
        )
        s.commit()
        assert not client_links.may_change_client(s, agency, picked[0])
        asked = ci.request_credit_note(
            s, accountant, written.row.id, reason="facture en double",
            request_key=secrets.token_urlsafe(24), now=NOW,
        )  # fmt: skip
        s.commit()
        ci.decide_credit_note(s, manager, asked.row.id, decision="approve", now=NOW)
        s.commit()
        assert client_links.may_change_client(s, agency, picked[0])
        assert len(s.scalars(select(ClientCreditNote.id)).all()) == 1
        assert ci.invoice_list(s, accountant).rows[0].status == ci.STATUS_CANCELLED
        for statement in (
            "UPDATE client_invoices SET total = 1",
            "DELETE FROM client_invoices",
            "UPDATE client_invoice_lines SET amount = 1",
            "DELETE FROM client_invoice_lines",
            "DELETE FROM client_invoice_sales",
            "UPDATE client_invoice_sales SET released_at = NULL, released_by_user_id = NULL, "
            "released_reason = NULL",
            "UPDATE client_credit_notes SET total = 1",
            "DELETE FROM client_credit_note_requests",
        ):
            _refused(s, agency, statement)
        assert len(s.scalars(select(ClientInvoice.id)).all()) == 1


def test_two_people_invoicing_the_same_sale_give_one_invoice(
    agency: int, app_engine: Engine
) -> None:
    with _session(app_engine, agency) as s:
        sale = _alpha_sales(s)[0]
    keys = [secrets.token_urlsafe(24) for _ in range(4)]
    errors = _run(*(lambda k=k: _invoice(app_engine, agency, k, sale) for k in keys))
    assert len(errors) == 3 and all(isinstance(e, AccountConflict) for e in errors)
    assert all("déjà sur la facture" in str(e) for e in errors)
    with _session(app_engine, agency) as s:
        live = s.scalars(
            select(ClientInvoiceSale).where(ClientInvoiceSale.released_at.is_(None))
        ).all()
        assert [h.sale_id for h in live] == [sale]


def test_six_invoices_at_once_get_six_numbers_without_a_gap(
    agency: int, app_engine: Engine
) -> None:
    with _session(app_engine, agency) as s:
        picked = _alpha_sales(s)
    assert len(picked) == SALES
    jobs = [lambda n=n: _invoice(app_engine, agency, secrets.token_urlsafe(24), n) for n in picked]
    assert _run(*jobs) == []
    with _session(app_engine, agency) as s:
        assert s.scalars(select(ClientInvoice.seq).order_by(ClientInvoice.seq)).all() == list(
            range(1, SALES + 1)
        )


def test_a_double_click_racing_itself_issues_once(agency: int, app_engine: Engine) -> None:
    with _session(app_engine, agency) as s:
        sale = _alpha_sales(s)[0]
    key = secrets.token_urlsafe(24)
    assert _run(*(lambda: _invoice(app_engine, agency, key, sale) for _ in range(4))) == []
    with _session(app_engine, agency) as s:
        assert len(s.scalars(select(ClientInvoice.id)).all()) == 1


def test_an_agent_saving_a_sale_never_waits_for_an_invoice(agency: int, app_engine: Engine) -> None:
    """An invoice holds the clients' lock over a sale; the agent edits that very sale meanwhile
    and is done first. The invoice keeps the version it read, and says what differs."""
    with _session(app_engine, agency) as holder:
        accountant = _user(holder, "accountant")
        first = _alpha_sales(holder)[0]
        written = ci.create_invoice(
            holder, accountant, _client(holder, "Alpha Compte"), sale_ids=[first],
            request_key=secrets.token_urlsafe(24), now=NOW,
        )  # fmt: skip

        def agent() -> None:
            with _session(app_engine, agency) as s:
                sales.edit_sale(
                    s, _user(s, "manager"), first, sale_data("Alpha Compte", P1, pb="900"),
                    "prix corrigé", now=NOW,
                )  # fmt: skip
                s.commit()
                client_links.link_after_save(s, agency, first, NOW)  # tries, never waits

        assert _run(agent) == []  # done while the invoice still holds its lock
        holder.commit()
        view = ci.get_invoice(holder, accountant, written.row.id).view
        assert view.invoice.total == 1000 and view.changed


def test_a_move_waits_for_an_invoice_then_is_refused_with_its_number(
    rls_db: RlsDatabase, agency: int, app_engine: Engine
) -> None:
    with _session(app_engine, agency) as holder:
        accountant = _user(holder, "accountant")
        alpha, beta = _client(holder, "Alpha Compte"), _client(holder, "Beta Compte")
        first = _alpha_sales(holder)[0]
        written = ci.create_invoice(
            holder, accountant, alpha, sale_ids=[first], request_key=secrets.token_urlsafe(24),
            now=NOW,
        )  # fmt: skip
        refused: list[str] = []

        def mover() -> None:
            with _session(app_engine, agency) as s:
                try:
                    clients.attach_sale(
                        s, _user(s, "manager"), first, beta, seen_version=1, seen_client=alpha,
                        now=NOW,
                    )  # fmt: skip
                except clients.ClientConflict as exc:
                    refused.append(str(exc))
                    s.rollback()

        thread = threading.Thread(target=mover)
        thread.start()
        _wait_for_a_blocked_lock(rls_db.owner_url)
        holder.commit()
        thread.join(WAIT_S)
        assert refused and written.row.number in refused[0]

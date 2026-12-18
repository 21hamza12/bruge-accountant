"""Client accounts on a real Postgres server, as the application role and in single-role mode,
under FORCE row-level security. Skipped without a server: these run in CI. What SQLite cannot
show: two people recording at once, a double click racing itself, a sale saved while a payment
is being recorded, and the append-only triggers against the application role."""

from __future__ import annotations

import secrets
import threading
from collections.abc import Callable, Iterator
from decimal import Decimal

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app import client_accounts as ca
from app import client_links, clients, sales
from app.db import make_engine, make_session_factory
from app.models import Client, ClientPayment, ClientPaymentChoice, User
from app.tenancy import bind_tenant
from tests.client_support import NOW, P1, P2, Office, sale_data
from tests.conftest import RlsDatabase
from tests.test_clients_postgres import _wait_for_a_blocked_lock

WAIT_S = 20
D = Decimal


@pytest.fixture
def agency(rls_db: RlsDatabase) -> int:
    engine = make_engine(rls_db.owner_url)
    try:
        with make_session_factory(engine)() as s:
            office = Office(s)
            office.swept("Alpha Compte", P1, pb="10000")
            office.swept("Alpha Compte", P1, pb="5000")
            office.swept("Beta Compte", P2)
            return office.agency_id
    finally:
        engine.dispose()


@pytest.fixture
def app_engine(rls_db: RlsDatabase, agency: int) -> Iterator[Engine]:
    engine = make_engine(rls_db.app_url)
    yield engine
    engine.dispose()


def _session(engine: Engine, agency: int) -> Session:
    s = make_session_factory(engine)()
    bind_tenant(s, agency)
    return s


def _user(s: Session, role: str) -> User:
    return s.scalars(select(User).where(User.role == role)).one()


def _client(s: Session, name: str) -> int:
    return int(s.scalars(select(Client.id).where(Client.name == name)).one())


def _pay(engine: Engine, agency: int, amount: str, key: str, *chosen: int) -> None:
    with _session(engine, agency) as s:
        actor = _user(s, "accountant")
        ca.record_payment(
            s,
            actor,
            _client(s, "Alpha Compte"),
            amount=amount,
            method="cash",
            received_by_user_id=actor.id,
            request_key=key,
            chosen=chosen,
            now=NOW,
        )
        s.commit()


def _run(*jobs: Callable[[], None]) -> list[BaseException]:
    errors: list[BaseException] = []

    def guarded(job: Callable[[], None]) -> None:
        try:
            job()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=guarded, args=(job,)) for job in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(WAIT_S)
    assert not any(t.is_alive() for t in threads), "a request hung"
    return errors


def test_the_whole_account_as_the_application_role(agency: int, app_engine: Engine) -> None:
    with _session(app_engine, agency) as s:
        accountant, manager = _user(s, "accountant"), _user(s, "manager")
        alpha = _client(s, "Alpha Compte")
        sale = sorted(x.sale_id for x in ca.get_account(s, accountant, alpha).sales)[1]
        paid = ca.record_payment(
            s,
            accountant,
            alpha,
            amount="20000",
            method="cash",
            received_by_user_id=manager.id,
            request_key=secrets.token_urlsafe(24),
            chosen=[sale],
            now=NOW,
        )
        s.commit()
        assert not client_links.may_change_client(s, agency, sale)
        back = ca.request_refund(
            s,
            accountant,
            alpha,
            amount="5000",
            method="cash",
            reason="billet annulé",
            request_key=secrets.token_urlsafe(24),
            now=NOW,
        )
        s.commit()
        ca.decide(s, manager, decision="approve", refund_id=back.row.id, now=NOW)
        ca.withdraw_choice(s, accountant, paid.row.id, sale, now=NOW)
        s.commit()
        assert ca.get_account(s, accountant, alpha).balance == 0
        assert ca.account_list(s, accountant).rows[0].client.name == "Beta Compte"
        for statement in (
            "UPDATE client_payments SET amount = 1",
            "DELETE FROM client_payments",
            "DELETE FROM client_payment_choices",
            "UPDATE client_payment_choices SET withdrawn_at = NULL, withdrawn_by_user_id = NULL, "
            "withdrawn_reason = NULL",
        ):
            _refused(s, agency, statement)
        assert len(s.scalars(select(ClientPayment.id)).all()) == 1
        assert len(s.scalars(select(ClientPaymentChoice.id)).all()) == 1


def _refused(s: Session, agency: int, statement: str) -> None:
    """Refused (no grant for the application role, a trigger) or, where no policy allows it
    (single-role mode under FORCE row-level security), touching no row at all."""
    try:
        done = s.execute(text(statement))
    except DBAPIError:
        s.rollback()
        bind_tenant(s, agency)
        return
    assert done.rowcount == 0, statement  # type: ignore[attr-defined]
    s.rollback()
    bind_tenant(s, agency)


def test_two_people_recording_at_once_get_two_numbers_without_a_gap(
    agency: int, app_engine: Engine
) -> None:
    keys = [secrets.token_urlsafe(24) for _ in range(6)]
    errors = _run(*(lambda k=k: _pay(app_engine, agency, "1000", k) for k in keys))
    assert errors == []
    with _session(app_engine, agency) as s:
        numbers = s.scalars(select(ClientPayment.seq).order_by(ClientPayment.seq)).all()
        assert numbers == [1, 2, 3, 4, 5, 6]


def test_a_double_click_racing_itself_writes_once(agency: int, app_engine: Engine) -> None:
    key = secrets.token_urlsafe(24)
    assert _run(*(lambda: _pay(app_engine, agency, "1000", key) for _ in range(4))) == []
    with _session(app_engine, agency) as s:
        assert len(s.scalars(select(ClientPayment.id)).all()) == 1


def test_an_agent_saving_a_sale_never_waits_for_a_payment(agency: int, app_engine: Engine) -> None:
    """A payment holds the clients' lock and ticks a sale; the agent edits and voids that very
    sale meanwhile, and is done before the payment commits. The account then reads the sale as
    it is."""
    with _session(app_engine, agency) as holder:
        accountant = _user(holder, "accountant")
        alpha = _client(holder, "Alpha Compte")
        first = min(x.sale_id for x in ca.get_account(holder, accountant, alpha).sales)
        ca.record_payment(
            holder,
            accountant,
            alpha,
            amount="3000",
            method="cash",
            received_by_user_id=accountant.id,
            request_key=secrets.token_urlsafe(24),
            chosen=[first],
            now=NOW,
        )

        def agent() -> None:
            with _session(app_engine, agency) as s:
                manager = _user(s, "manager")
                sales.edit_sale(
                    s,
                    manager,
                    first,
                    sale_data("Alpha Compte", P1, pb="2000"),
                    "prix corrigé",
                    now=NOW,
                )
                s.commit()
                client_links.link_after_save(s, agency, first, NOW)  # tries, never waits

        assert _run(agent) == []  # done while the payment still holds its lock
        holder.commit()
        acc = ca.get_account(holder, accountant, alpha)
        line = acc.line(first)
        assert line is not None and line.price == D("2000.00") and line.remaining == 0
        assert acc.balance == D("4000.00")  # 2 000 + 5 000 - 3 000: the extra 1 000 went on
        assert acc.line(max(x.sale_id for x in acc.sales)).remaining == D("4000.00")  # type: ignore[union-attr]
        assert client_links.sweep(holder, agency, NOW) == 0


def test_a_move_waits_for_a_payment_then_is_refused_with_its_number(
    rls_db: RlsDatabase, agency: int, app_engine: Engine
) -> None:
    with _session(app_engine, agency) as holder:
        accountant = _user(holder, "accountant")
        alpha, beta = _client(holder, "Alpha Compte"), _client(holder, "Beta Compte")
        first = min(x.sale_id for x in ca.get_account(holder, accountant, alpha).sales)
        ca.record_payment(
            holder,
            accountant,
            alpha,
            amount="3000",
            method="cash",
            received_by_user_id=accountant.id,
            request_key=secrets.token_urlsafe(24),
            chosen=[first],
            now=NOW,
        )
        refused: list[str] = []

        def mover() -> None:
            with _session(app_engine, agency) as s:
                manager = _user(s, "manager")
                try:
                    clients.attach_sale(
                        s, manager, first, beta, seen_version=1, seen_client=alpha, now=NOW
                    )
                except clients.ClientConflict as exc:
                    refused.append(str(exc))
                    s.rollback()

        thread = threading.Thread(target=mover)
        thread.start()
        _wait_for_a_blocked_lock(rls_db.owner_url)
        holder.commit()
        thread.join(WAIT_S)
        assert refused and "RG" in refused[0]
        live = holder.scalars(
            select(ClientPaymentChoice).where(ClientPaymentChoice.withdrawn_at.is_(None))
        ).all()
        assert [c.sale_id for c in live] == [first]

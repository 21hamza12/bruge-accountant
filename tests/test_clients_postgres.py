"""Clients on a real Postgres server, as the application role and in single-role mode, under FORCE
row-level security. Skipped without a server: these run in CI. What SQLite cannot show: the
advisory lock, two requests at once, and a save that never waits for another matching."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator

import pytest
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session

from app import client_links, clients, sales
from app.db import make_engine, make_session_factory
from app.models import Client, Sale, SaleClient, User
from app.tenancy import bind_tenant
from tests.client_support import NOW, P1, P2, Office, sale_data
from tests.conftest import RlsDatabase

WAIT_S = 20


@pytest.fixture
def agency(rls_db: RlsDatabase) -> int:
    engine = make_engine(rls_db.owner_url)
    try:
        with make_session_factory(engine)() as s:
            return Office(s).agency_id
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


def _manager(s: Session) -> User:
    return s.scalars(select(User).where(User.role == "manager")).one()


def _sell(s: Session, name: str, phone: str | None = None) -> int:
    sale = sales.create_sale(s, _manager(s), sale_data(name, phone), now=NOW)
    s.commit()
    return sale.sale.id


def _run(*jobs: Callable[[], None]) -> None:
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
    assert errors == []


def _wait_for_a_blocked_lock(url: str) -> None:
    watcher = make_engine(url)
    deadline = time.monotonic() + WAIT_S
    try:
        with watcher.connect() as conn:
            while time.monotonic() < deadline:
                blocked = text(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                )
                if conn.execute(blocked).scalar():
                    return
                conn.commit()
                time.sleep(0.05)
        pytest.fail("nobody waited for the lock")
    finally:
        watcher.dispose()


def test_the_whole_flow_as_the_application_role(agency: int, app_engine: Engine) -> None:
    with _session(app_engine, agency) as s:
        manager = _manager(s)
        first, nobody = _sell(s, "Alpha", P1), _sell(s, "CLIENT")
        _sell(s, "Beta", P2)
        assert client_links.sweep(s, agency, NOW) == 0
        keep, gone = s.scalars(select(Client).order_by(Client.seq)).all()
        clients.attach_sale(s, manager, nobody, keep.id, seen_version=1, seen_client=None, now=NOW)
        clients.edit_client(s, manager, keep.id, name="Alpha Bis", phone=P1, now=NOW)
        clients.merge_clients(s, manager, keep_id=keep.id, merge_id=gone.id, now=NOW)
        s.commit()
        assert clients.client_sales(s, manager, keep.id).total == 3
        assert clients.list_clients(s, manager, gone.code).rows[0].client.id == keep.id
        assert first in {line.sale_id for line in clients.client_sales(s, manager, keep.id).rows}


def test_a_wrong_confirmation_is_undone_as_the_application_role(
    agency: int, app_engine: Engine
) -> None:
    """The pairs and their history under FORCE RLS and the app role's grants: remember, move,
    forget, detach; the retired row is never edited again (the trigger)."""
    with _session(app_engine, agency) as s:
        manager = _manager(s)
        _sell(s, "Ahmed Synth", P1)
        first = _sell(s, "Fatima Synth", P1)
        assert client_links.sweep(s, agency, NOW) == 0
        [ahmed] = s.scalars(select(Client)).all()
        clients.attach_sale(s, manager, first, ahmed.id, seen_version=1, seen_client=None, now=NOW)
        s.commit()
        second = _sell(s, "Fatima Synth", P1)
        assert client_links.sweep(s, agency, NOW) == 0
        link = s.get(SaleClient, (agency, second), populate_existing=True)
        assert link is not None and link.client_id == ahmed.id and link.via_alias_id is not None
        fatima = clients.attach_sale_to_new(
            s, manager, first, name="Fatima Synth", phone="", request_key="p" * 24,
            seen_version=1, seen_client=ahmed.id, now=NOW,
        )  # fmt: skip
        s.commit()
        link = s.get(SaleClient, (agency, second), populate_existing=True)
        assert link is not None and (link.status, link.former_client_id) == ("recheck", ahmed.id)
        assert link.suggested_client_id == fatima.id
        [pair] = clients.remembered_names(s, manager, fatima.id)
        assert clients.forget_name(s, manager, fatima.id, pair.id, now=NOW) == 0
        clients.detach_sale(s, manager, first, seen_version=1, seen_client=fatima.id, now=NOW)
        s.commit()
        actions = s.scalars(text("SELECT action FROM client_alias_events ORDER BY id")).all()
        assert actions == ["remembered", "moved", "remembered", "forgotten"]


def test_two_sales_of_the_same_new_client_at_once_give_one_client(
    agency: int, app_engine: Engine
) -> None:
    barrier = threading.Barrier(2)

    def agent() -> None:
        with _session(app_engine, agency) as s:
            sale = _sell(s, "Alpha", P1)
            barrier.wait(WAIT_S)
            client_links.link_after_save(s, agency, sale, NOW)

    _run(agent, agent)
    with _session(app_engine, agency) as s:
        assert client_links.sweep(s, agency, NOW) == 0
        assert [c.code for c in s.scalars(select(Client))] == ["CU2612-0001"]
        assert s.scalar(select(func.count(SaleClient.client_id))) == 2


def test_a_second_matching_waits_and_sees_the_client_of_the_first(
    rls_db: RlsDatabase, agency: int, app_engine: Engine, request: pytest.FixtureRequest
) -> None:
    holder = _session(app_engine, agency)
    request.addfinalizer(holder.close)
    one, two = _sell(holder, "Alpha"), _sell(holder, "Alpha")
    client_links.sync_sales(holder, agency, NOW, sale_ids=(one,))  # created, not committed

    def second() -> None:
        with _session(app_engine, agency) as s:
            client_links.sync_sales(s, agency, NOW, sale_ids=(two,))
            s.commit()

    def first_commits() -> None:
        _wait_for_a_blocked_lock(rls_db.owner_url)
        holder.commit()

    _run(second, first_commits)
    with _session(app_engine, agency) as s:
        assert s.scalar(select(func.count()).select_from(Client)) == 1


def test_a_save_never_waits_for_another_matching(agency: int, app_engine: Engine) -> None:
    with _session(app_engine, agency) as holder:
        client_links.lock_clients(holder, agency)

        def agent() -> None:
            with _session(app_engine, agency) as s:
                client_links.link_after_save(s, agency, _sell(s, "Alpha"), NOW)

        _run(agent)  # done while the lock is still held
        assert holder.scalar(select(func.count()).select_from(Sale)) == 1
        assert client_links.pending_count(holder, agency) == 1
        holder.rollback()
        assert client_links.sweep(holder, agency, NOW) == 0


def test_a_sale_being_edited_and_a_matching_do_not_deadlock(
    agency: int, app_engine: Engine
) -> None:
    with _session(app_engine, agency) as s:
        sale = _sell(s, "Alpha")
        client_links.link_after_save(s, agency, sale, NOW)

    def edits() -> None:
        with _session(app_engine, agency) as s:
            for n in range(8):
                sales.edit_sale(
                    s, _manager(s), sale, sale_data("Alpha", pb=str(25000 + n)), "prix corrigé",
                    now=NOW,
                )  # fmt: skip
                s.commit()

    def matchings() -> None:
        with _session(app_engine, agency) as s:
            for _ in range(8):
                client_links.sync_sales(s, agency, NOW)
                s.commit()

    _run(edits, matchings)
    with _session(app_engine, agency) as s:
        assert client_links.sweep(s, agency, NOW) == 0
        assert s.scalar(select(func.count()).select_from(Client)) == 1


def test_an_unbound_session_matches_nothing(app_engine: Engine, agency: int) -> None:
    with make_session_factory(app_engine)() as s:
        assert client_links.sync_sales(s, agency, NOW) == 0


def test_a_batch_skips_a_sale_being_edited_instead_of_waiting(
    agency: int, app_engine: Engine
) -> None:
    with _session(app_engine, agency) as holder:
        busy, free = _sell(holder, "Alpha", P1), _sell(holder, "Beta", P2)
        holder.execute(select(Sale).where(Sale.id == busy).with_for_update())  # an edit, held

        def batch() -> None:
            with _session(app_engine, agency) as s:
                assert client_links.sync_sales(s, agency, NOW) == 1
                s.commit()

        _run(batch)  # returns at once
        holder.rollback()
        assert client_links.pending_count(holder, agency) == 1
        assert client_links.sweep(holder, agency, NOW) == 0
        assert holder.scalar(select(func.count()).select_from(Client)) == 2
        del free


def test_the_clients_lock_bounds_every_other_wait(agency: int, app_engine: Engine) -> None:
    with _session(app_engine, agency) as s:
        client_links.lock_clients(s, agency)
        assert s.scalar(text("SHOW lock_timeout")) == "2s"
        s.rollback()

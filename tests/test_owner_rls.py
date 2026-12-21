"""Row-level security of the platform owner (migration 0026), on a real Postgres, in both
deployment modes (``rls_db``: a separate app role, and single-role). Skipped on SQLite.

What it proves: an agency binding (any role) never sees or writes an owner row; the owner
binding reads agencies' metadata, users and sessions (to count them) and nothing of an agency's
business; only the owner binding changes an agency; payments are append-only. Every name and
number is invented."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import create_engine, delete, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.orm import Session

from app.auth.sessions import hash_token
from app.db import make_engine, make_session_factory
from app.models import (
    Agency,
    OwnerPayment,
    OwnerPaymentCancellation,
    OwnerSession,
    Partner,
    PlatformOwner,
    User,
    UserSession,
)
from app.owner import agencies as owner_agencies
from app.owner.auth import create_owner
from app.tenancy import bind_owner, bind_tenant, lookup_scope
from tests.conftest import RlsDatabase
from tests.rls_support import NOW, Tenant, seed_tenant
from tests.test_rls import SCOPED_MODELS

OWNER_TABLES = (PlatformOwner, OwnerSession, OwnerPayment, OwnerPaymentCancellation)
OWNER_PHONE = "+22299887766"
OTHER_OWNER_PHONE = "+22299887755"
OWNER_TOKEN_HASH = hash_token("owner-token-for-the-rls-tests")
# What the owner binding may read of the tables that existed before 0026.
OWNER_READABLE = {Agency, User, UserSession}


@dataclass(frozen=True)
class OwnerWorld:
    db: RlsDatabase
    a: Tenant
    b: Tenant
    owner_id: int
    other_owner_id: int
    payment_id: int


@contextmanager
def session_for(url: str) -> Iterator[Session]:
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as s:
            yield s
    finally:
        engine.dispose()


def count(s: Session, model: Any) -> int:
    return s.scalar(select(func.count()).select_from(model)) or 0


def affected(result: Any) -> int:
    rowcount: int = result.rowcount
    return rowcount


@pytest.fixture
def world(rls_db: RlsDatabase) -> OwnerWorld:
    a = seed_tenant(rls_db.owner_url, "agency-a", "+22211111111", "a1" * 32, 3940000000)
    b = seed_tenant(rls_db.owner_url, "agency-b", "+22222222222", "b2" * 32, 3950000000)
    with session_for(rls_db.owner_url) as s:
        owner_id = create_owner(s, OWNER_PHONE, "Propriétaire", "x" * 20, NOW, "pytest")
    with session_for(rls_db.owner_url) as s:
        other_id = create_owner(s, OTHER_OWNER_PHONE, "Autre", "x" * 20, NOW, "pytest")
    with session_for(rls_db.owner_url) as s:
        bind_owner(s, owner_id)
        s.add(
            OwnerSession(
                owner_id=owner_id,
                token_hash=OWNER_TOKEN_HASH,
                csrf_token="c" * 43,
                last_seen_at=NOW,
                idle_expires_at=NOW + timedelta(days=36500),
                absolute_expires_at=NOW + timedelta(days=36500),
            )
        )
        payment = OwnerPayment(
            agency_id=a.agency_id, amount=Decimal("1000"), currency="MRU",
            paid_on=date(2026, 12, 1), method="cash", recorded_by_owner_id=owner_id,
            request_key="k" * 32,
        )  # fmt: skip
        s.add(payment)
        s.flush()
        s.add(
            OwnerPaymentCancellation(
                payment_id=payment.id, reason="saisi deux fois", cancelled_by_owner_id=owner_id
            )
        )
        s.commit()
        payment_id = payment.id
    return OwnerWorld(rls_db, a, b, owner_id, other_id, payment_id)


def violates(exc: BaseException) -> bool:
    message = str(exc)
    return "row-level security" in message or "permission denied" in message


# --- the agencies never reach the owner's rows -------------------------------------------------


@pytest.mark.parametrize("model", OWNER_TABLES, ids=lambda m: m.__tablename__)
def test_an_agency_binding_sees_no_owner_row(world: OwnerWorld, model: Any) -> None:
    with session_for(world.db.app_url) as s:
        bind_tenant(s, world.a.agency_id)
        assert count(s, model) == 0
    with session_for(world.db.app_url) as s:
        assert count(s, model) == 0  # unbound: nothing either


def test_an_agency_binding_cannot_write_any_owner_row(world: OwnerWorld) -> None:
    attempts: list[Any] = [
        PlatformOwner(phone="+22299880000", display_name="Intrus", password_hash="x"),  # noqa: S106
        OwnerSession(
            owner_id=world.owner_id,
            token_hash="d" * 64,
            csrf_token="c" * 43,
            last_seen_at=NOW,
            idle_expires_at=NOW,
            absolute_expires_at=NOW,
        ),  # fmt: skip
        OwnerPayment(
            agency_id=world.a.agency_id,
            amount=Decimal("1"),
            currency="MRU",
            paid_on=date(2026, 12, 1),
            method="cash",
            recorded_by_owner_id=world.owner_id,
        ),  # fmt: skip
    ]
    for row in attempts:
        with session_for(world.db.app_url) as s:
            bind_tenant(s, world.a.agency_id)
            s.add(row)
            with pytest.raises(DBAPIError) as info:
                s.flush()
            assert violates(info.value), info.value


def test_an_agency_binding_cannot_change_any_agency_row(world: OwnerWorld) -> None:
    with session_for(world.db.app_url) as s:
        bind_tenant(s, world.a.agency_id)
        own = s.execute(update(Agency).values(suspended_at=None, name="Renommée"))
        assert affected(own) == 0  # the RESTRICTIVE owner_only_update policy
        s.commit()
    with session_for(world.db.app_url) as s:
        bind_tenant(s, world.a.agency_id)
        assert s.scalar(select(Agency.name)) == "AGENCY-A"


def test_an_unbound_app_session_cannot_create_an_agency(world: OwnerWorld) -> None:
    with session_for(world.db.app_url) as s:
        s.add(Agency(slug="new-one", name="New"))
        with pytest.raises(DBAPIError) as info:
            s.commit()
        assert violates(info.value)


# --- what the owner binding reads, and does not -----------------------------------------------


def test_the_owner_binding_reads_agencies_users_and_sessions_of_every_agency(
    world: OwnerWorld,
) -> None:
    with session_for(world.db.app_url) as s:
        bind_owner(s, world.owner_id)
        assert count(s, Agency) == 2 and count(s, User) == 2 and count(s, UserSession) == 2
        assert count(s, OwnerPayment) == 1 and count(s, OwnerPaymentCancellation) == 1
        assert count(s, PlatformOwner) == 1  # its own row only, not the other owner's
        rows = owner_agencies.overview(s)
        assert {r.agency.slug: r.staff for r in rows} == {"agency-a": 1, "agency-b": 1}


@pytest.mark.parametrize(
    "model",
    [m for m in SCOPED_MODELS if m not in OWNER_READABLE],
    ids=lambda m: m.__tablename__,
)
def test_the_owner_binding_sees_no_business_row_of_any_agency(
    world: OwnerWorld, model: Any
) -> None:
    with session_for(world.db.app_url) as s:
        bind_owner(s, world.owner_id)
        assert count(s, model) == 0


def test_the_owner_binding_writes_no_row_of_an_agency(world: OwnerWorld) -> None:
    with session_for(world.db.app_url) as s:
        bind_owner(s, world.owner_id)
        assert affected(s.execute(update(User).values(display_name="Changé"))) == 0
        s.add(Partner(agency_id=world.a.agency_id, name="INTRUS", name_key="intrus"))
        with pytest.raises(DBAPIError) as info:
            s.flush()
        assert violates(info.value)


def test_only_the_owner_binding_suspends_an_agency(world: OwnerWorld) -> None:
    with session_for(world.db.app_url) as s:
        bind_owner(s, world.owner_id)
        done = s.execute(
            update(Agency).where(Agency.id == world.a.agency_id).values(suspended_at=NOW)
        )
        assert affected(done) == 1
        s.commit()
    with session_for(world.db.app_url) as s:
        bind_tenant(s, world.a.agency_id)
        assert s.scalar(select(Agency.suspended_at)) is not None  # the agency sees its state


def test_an_owner_records_payments_in_its_own_name_only(world: OwnerWorld) -> None:
    with session_for(world.db.app_url) as s:
        bind_owner(s, world.owner_id)
        s.add(
            OwnerPayment(
                agency_id=world.b.agency_id, amount=Decimal("5"), currency="MRU",
                paid_on=date(2026, 12, 2), method="transfer",
                recorded_by_owner_id=world.other_owner_id,
            )
        )  # fmt: skip
        with pytest.raises(DBAPIError) as info:
            s.flush()
        assert violates(info.value)


def test_payments_and_cancellations_are_append_only_on_postgres(world: OwnerWorld) -> None:
    statements = [
        update(OwnerPayment).values(amount=Decimal("1")),
        delete(OwnerPayment),
        update(OwnerPaymentCancellation).values(reason="autre raison"),
        delete(OwnerPaymentCancellation),
    ]
    for statement in statements:
        with session_for(world.db.app_url) as s:
            bind_owner(s, world.owner_id)
            if world.db.mode == "app-role":
                with pytest.raises(ProgrammingError, match="permission denied"):
                    s.execute(statement)
            else:  # the owner role: no UPDATE or DELETE policy, so no row matches
                assert affected(s.execute(statement)) == 0
    with session_for(world.db.app_url) as s:
        bind_owner(s, world.owner_id)
        assert s.scalars(select(OwnerPayment.amount)).all() == [Decimal("1000.00")]


def test_the_owner_lookups_return_only_the_exact_value(world: OwnerWorld) -> None:
    with session_for(world.db.app_url) as s:
        lookup_scope(s, "app.owner_login_phone", OWNER_PHONE)
        assert s.scalars(select(PlatformOwner.id)).all() == [world.owner_id]
    with session_for(world.db.app_url) as s:
        lookup_scope(s, "app.owner_session_token_hash", OWNER_TOKEN_HASH)
        assert count(s, OwnerSession) == 1
        assert count(s, PlatformOwner) == 0  # the session lookup opens no owner row
    with session_for(world.db.app_url) as s:
        lookup_scope(s, "app.login_phone", OWNER_PHONE)  # the agencies' lookup: not an owner
        assert count(s, PlatformOwner) == 0


def test_the_owner_adds_an_agency_through_the_tenants_own_policies(world: OwnerWorld) -> None:
    with session_for(world.db.app_url) as s:
        bind_owner(s, world.owner_id)
        owner = s.scalars(select(PlatformOwner)).one()
        created = owner_agencies.create_agency(
            s, owner, slug="agency-c", name="Agency C", currency="MRU", direct_label="AGENCY C",
            manager_name="Responsable C", manager_phone="+22233333333", now=NOW,
        )  # fmt: skip
        assert created.temporary_password
        assert count(s, Agency) == 3
    with session_for(world.db.app_url) as s:
        bind_tenant(s, created.agency_id)
        assert s.scalars(select(User.phone)).all() == ["+22233333333"]
        # The tenant reads its own label (0027 adds a column; grants and policies are per table).
        assert s.scalars(select(Agency.direct_label)).all() == ["AGENCY C"]


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        ("platform_owners", {"SELECT", "UPDATE"}),
        ("owner_sessions", {"SELECT", "INSERT", "UPDATE"}),
        ("owner_payments", {"SELECT", "INSERT"}),
        ("owner_payment_cancellations", {"SELECT", "INSERT"}),
        ("agencies", {"SELECT", "INSERT", "UPDATE"}),
    ],
)
def test_the_app_role_grants(world: OwnerWorld, table: str, expected: set[str]) -> None:
    if world.db.mode != "app-role":
        pytest.skip("grants only exist when a separate app role is configured")
    engine = create_engine(world.db.owner_url)
    try:
        with engine.connect() as conn:
            privileges = set(
                conn.execute(
                    text(
                        "SELECT privilege_type FROM information_schema.role_table_grants "
                        "WHERE table_name = :t AND grantee = :g"
                    ),
                    {"t": table, "g": make_url(world.db.app_url).username},
                ).scalars()
            )
    finally:
        engine.dispose()
    assert privileges == expected


# --- owner_only_insert after grant-app-role (review I1, L2) --------------------------------------


def _policy_roles(owner_url: str) -> list[str] | None:
    engine = create_engine(owner_url)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT roles FROM pg_policies WHERE tablename = 'agencies' "
                    "AND policyname = 'owner_only_insert'"
                )
            ).first()
    finally:
        engine.dispose()
    return None if row is None else sorted(str(name) for name in row[0])


def _assert_no_agency_insert(world: OwnerWorld) -> None:
    """A tenant-bound app role inserts no agency, whatever the id: a fresh one bound as the
    tenant (only the RESTRICTIVE owner_only_insert policy can refuse that one), or its own."""
    with session_for(world.db.app_url) as s:
        fresh = int(s.scalar(text("SELECT nextval(pg_get_serial_sequence('agencies', 'id'))")))
        s.commit()
    for agency_id in (fresh, world.a.agency_id):
        with session_for(world.db.app_url) as s:
            bind_tenant(s, agency_id)
            s.add(Agency(id=agency_id, slug=f"intruse-{agency_id}", name="Intruse"))
            with pytest.raises(DBAPIError) as info:
                s.flush()
            assert violates(info.value), info.value


def _assert_no_agency_change(world: OwnerWorld) -> None:
    """A tenant-bound session changes nothing of its own agency row, column by column: no row
    matches (the RESTRICTIVE owner_only_update policy, every role)."""
    for values in (
        {"suspended_at": NOW},
        {"name": "Renommée"},
        {"slug": "renommee"},
        {"currency": "EUR"},
    ):
        with session_for(world.db.app_url) as s:
            bind_tenant(s, world.a.agency_id)
            done = s.execute(update(Agency).where(Agency.id == world.a.agency_id).values(**values))
            assert affected(done) == 0, values
            s.commit()
    with session_for(world.db.app_url) as s:
        bind_tenant(s, world.a.agency_id)
        row = s.execute(select(Agency.slug, Agency.name, Agency.currency, Agency.suspended_at))
        assert tuple(row.one()) == ("agency-a", "AGENCY-A", "MRU", None)
        assert count(s, Agency) == 1


def test_a_tenant_bound_session_cannot_create_or_change_an_agency(world: OwnerWorld) -> None:
    if world.db.mode == "app-role":
        _assert_no_agency_insert(world)
    # In single-role mode the owner is the connection and adds agencies (add-agency,
    # bootstrap-agency): owner_only_insert is for the app role only. Updates are refused to all.
    _assert_no_agency_change(world)


def test_grant_app_role_creates_the_owner_only_insert_policy_for_its_role(
    world: OwnerWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    """A role granted after 0026 ran (here: the policy dropped, as for a role created later)
    gets the policy from ``grant-app-role``, and running it again changes nothing."""
    if world.db.mode != "app-role":
        pytest.skip("grants only exist when a separate app role is configured")
    from app.cli import main

    role = str(make_url(world.db.app_url).username)
    assert _policy_roles(world.db.owner_url) == [role]  # made by the migration
    engine = create_engine(world.db.owner_url)
    try:
        with engine.begin() as conn:
            conn.execute(text("DROP POLICY owner_only_insert ON agencies"))
    finally:
        engine.dispose()
    assert _policy_roles(world.db.owner_url) is None
    for _ in range(2):
        assert main(["grant-app-role", role, "--db", world.db.owner_url]) == 0
        assert _policy_roles(world.db.owner_url) == [role]
    capsys.readouterr()
    _assert_no_agency_insert(world)
    _assert_no_agency_change(world)

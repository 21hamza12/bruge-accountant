"""Migration 0024: the client opening balances (SQLite here; row-level security, the grants and
the Postgres trigger on a server are in tests/test_rls.py, in CI). The Postgres SQL is also
generated offline and its names checked."""

from __future__ import annotations

import io
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.schema import CheckConstraint, ForeignKeyConstraint, UniqueConstraint

from app.db import Base, make_engine, make_session_factory
from app.db_roles import GRANTS
from app.models import (
    CLIENT_DATE_FLOOR,
    CLIENT_DECISIONS,
    MAX_OPENING_NOTE,
    MIN_REASON_LENGTH,
    ClientOpeningBalance,
    ClientOpeningBalanceCancellation,
    ClientOpeningBalanceDecision,
)
from app.tenancy import rebind_tenant
from tests.client_support import NOW, Office
from tests.conftest import alembic_config, migrate

TABLES = (
    "client_opening_balances",
    "client_opening_balance_decisions",
    "client_opening_balance_cancellations",
)


def _is_postgres(url: str) -> bool:
    return make_url(url).get_backend_name() == "postgresql"


def _module() -> Any:
    revision = ScriptDirectory.from_config(alembic_config("sqlite://")).get_revision("0024")
    assert revision is not None
    return revision.module


def _postgres_sql() -> str:
    module = _module()
    out = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": out, "target_metadata": Base.metadata},
    )
    with Operations.context(context):
        module._create_tables()
        module._postgres_rules()
    return out.getvalue()


def _objects(url: str) -> set[str]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT name FROM sqlite_master WHERE sql IS NOT NULL"))
            return {str(n) for n in rows.scalars()}
    finally:
        engine.dispose()


def test_0024_follows_0023_and_is_the_head() -> None:
    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    revision = script.get_revision("0024")
    assert revision is not None and revision.down_revision == "0023"
    assert len(script.get_heads()) == 1  # 0025 is the head now: see test_migration_0025


def test_grants_follow_the_design() -> None:
    for table in TABLES:
        assert GRANTS[table] == "SELECT, INSERT", table


def test_the_frozen_copies_match_the_models() -> None:
    module = _module()
    assert ", ".join(f"'{d}'" for d in CLIENT_DECISIONS) == module.DECISION_VALUES
    assert module.MIN_REASON == MIN_REASON_LENGTH and module.DATE_FLOOR == CLIENT_DATE_FLOOR
    assert module.MAX_NOTE == MAX_OPENING_NOTE
    assert tuple(module.TABLES) == TABLES


def test_up_and_down_on_sqlite(db_url: str) -> None:
    if _is_postgres(db_url):
        pytest.skip("SQLite objects")
    cfg = alembic_config(db_url)
    migrate(db_url, revision="0023")
    before = _objects(db_url)
    command.upgrade(cfg, "0024")
    added = _objects(db_url) - before
    assert set(TABLES) <= added and set(_module().SQLITE_TRIGGERS) <= added
    assert {"ix_client_opening_balances_agency_client"} <= added
    command.downgrade(cfg, "0023")
    assert _objects(db_url) == before
    command.upgrade(cfg, "0024")
    assert _objects(db_url) - before == added


def _shape(url: str) -> dict[str, Any]:
    engine = create_engine(url)
    try:
        insp = inspect(engine)
        return {
            name: {
                "columns": {
                    c["name"]: (c["nullable"], str(c["type"]).upper(), str(c["default"]))
                    for c in insp.get_columns(name)
                },
                "pk": insp.get_pk_constraint(name)["constrained_columns"],
                "unique": sorted(
                    (str(u["name"]), u["column_names"]) for u in insp.get_unique_constraints(name)
                ),
                "indexes": {
                    i["name"]: (i["column_names"], i["unique"]) for i in insp.get_indexes(name)
                },
                "foreign_keys": sorted(
                    (str(fk["name"]), fk["constrained_columns"], fk["referred_table"])
                    for fk in insp.get_foreign_keys(name)
                ),
                "checks": sorted(
                    (str(c["name"]), " ".join(str(c["sqltext"]).split()))
                    for c in insp.get_check_constraints(name)
                ),
            }
            for name in TABLES
        }
    finally:
        engine.dispose()


def test_the_migrated_tables_match_the_models(db_url: str, tmp_path: Path) -> None:
    if _is_postgres(db_url):
        pytest.skip("compared on SQLite")
    migrate(db_url)
    model_url = f"sqlite:///{tmp_path / 'model.db'}"
    model_engine = create_engine(model_url)
    Base.metadata.create_all(model_engine)
    model_engine.dispose()
    migrated, model = _shape(db_url), _shape(model_url)
    for table in TABLES:
        for part in model[table]:
            assert migrated[table][part] == model[table][part], (table, part)


def test_the_postgres_statements_use_the_models_names() -> None:
    sql = _postgres_sql()
    for name in TABLES:
        table = Base.metadata.tables[name]
        assert f"CREATE TABLE {name} (" in sql
        for constraint in table.constraints:
            if isinstance(constraint, CheckConstraint | ForeignKeyConstraint | UniqueConstraint):
                stored = postgresql.dialect().identifier_preparer.format_constraint(constraint)  # type: ignore[no-untyped-call]
                assert f"CONSTRAINT {stored} " in sql, stored
                assert len(str(stored)) <= 63, stored
        for index in table.indexes:
            assert f"INDEX {index.name} ON {name} " in sql, index.name
        assert f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY" in sql
        assert f"CREATE POLICY tenant_read ON {name} " in sql
        assert f"CREATE POLICY tenant_insert ON {name} " in sql
        assert f"CREATE POLICY tenant_update ON {name}" not in sql
        assert f"CREATE TRIGGER trg_{name}_append_only BEFORE UPDATE OR DELETE ON {name}" in sql
        assert f"ck_{name}_ck_" not in sql
    assert "WHERE request_key IS NOT NULL" in sql
    assert "SET search_path = pg_catalog, public, pg_temp" in sql
    assert "FOR DELETE" not in sql and "FOR UPDATE" not in sql and "INSERT INTO" not in sql


@pytest.fixture
def office(db_url: str) -> Any:
    migrate(db_url)
    engine = make_engine(db_url)
    with make_session_factory(engine)() as s:
        yield Office(s)
    engine.dispose()


def _client(w: Office) -> int:
    client = w.found("Alpha Test")
    return client.id


def _opening(w: Office, client_id: int, **kw: Any) -> ClientOpeningBalance:
    fields: dict[str, Any] = {
        "agency_id": w.agency_id, "client_id": client_id, "as_of": date(2026, 1, 1),
        "amount": 45000, "note": None, "needs_approval": True,
        "created_by_user_id": w.accountant.id, **kw,
    }  # fmt: skip
    return ClientOpeningBalance(**fields)


def _fails(w: Office, row: Any) -> None:
    w.db.add(row)
    with pytest.raises(IntegrityError):
        w.db.commit()
    w.db.rollback()
    rebind_tenant(w.db, w.agency_id)


@pytest.mark.parametrize(
    "bad",
    [
        {"amount": 0},
        {"amount": -5},
        {"as_of": date(2019, 12, 31)},
        {"note": "   "},
        {"note": "x" * (MAX_OPENING_NOTE + 1)},
        {"request_key": ""},
        {"client_id": 999_999},  # no such client of the agency
    ],
    ids=str,
)
def test_the_opening_balance_checks(office: Office, bad: dict[str, Any]) -> None:
    client = _client(office)
    office.db.add(_opening(office, client, request_key="k" * 20))
    office.db.commit()
    _fails(office, _opening(office, bad.pop("client_id", client), **bad))


def test_the_request_key_is_unique(office: Office) -> None:
    client = _client(office)
    office.db.add(_opening(office, client, request_key="k" * 20))
    office.db.commit()
    _fails(office, _opening(office, client, request_key="k" * 20))
    # the key is its author's: another person's form may carry the same one
    office.db.add(
        _opening(office, client, request_key="k" * 20, created_by_user_id=office.manager.id)
    )
    office.db.commit()


@pytest.mark.parametrize(
    ("decision", "note"), [("approve", "ok"), ("approve", None), ("reject", "motif valable")]
)
def test_an_approvals_note_may_be_short(office: Office, decision: str, note: str | None) -> None:
    client = _client(office)
    opening = _opening(office, client)
    office.db.add(opening)
    office.db.commit()
    office.db.add(
        ClientOpeningBalanceDecision(
            agency_id=office.agency_id, opening_id=opening.id, decision=decision, note=note,
            decided_by_user_id=office.manager.id, created_at=NOW,
        )
    )  # fmt: skip
    office.db.commit()


@pytest.mark.parametrize(
    ("decision", "note"), [("reject", None), ("reject", "  non "), ("approve", "   ")]
)
def test_a_refusal_says_why_and_a_note_is_never_blank(
    office: Office, decision: str, note: str | None
) -> None:
    client = _client(office)
    opening = _opening(office, client)
    office.db.add(opening)
    office.db.commit()
    _fails(
        office,
        ClientOpeningBalanceDecision(
            agency_id=office.agency_id, opening_id=opening.id, decision=decision, note=note,
            decided_by_user_id=office.manager.id, created_at=NOW,
        ),
    )  # fmt: skip


def _refused(office: Office, statement: str) -> None:
    """The statement changes nothing. SQLite's triggers refuse it. On Postgres a table with no
    UPDATE or DELETE policy hides every row from the statement before its trigger is reached,
    so it touches no row at all; as the app role (no such grant) it is a ProgrammingError."""
    try:
        done = office.db.execute(text(statement))
    except (IntegrityError, ProgrammingError):  # a trigger, or a role with no such right
        touched = None
    else:
        touched = done.rowcount  # type: ignore[attr-defined]
    office.db.rollback()
    rebind_tenant(office.db, office.agency_id)
    if touched is not None:
        assert _is_postgres(str(office.db.get_bind().engine.url)), statement
        assert touched == 0, statement


def test_opening_balances_are_append_only(office: Office) -> None:
    client = _client(office)
    opening = _opening(office, client)
    office.db.add(opening)
    office.db.commit()
    office.db.add_all(
        [
            ClientOpeningBalanceDecision(
                agency_id=office.agency_id, opening_id=opening.id, decision="approve",
                decided_by_user_id=office.manager.id, created_at=NOW,
            ),
            ClientOpeningBalanceCancellation(
                agency_id=office.agency_id, opening_id=opening.id, reason="saisi deux fois",
                cancelled_by_user_id=office.manager.id, created_at=NOW,
            ),
        ]
    )  # fmt: skip
    office.db.commit()
    for statement in (
        "UPDATE client_opening_balances SET amount = 5",
        "UPDATE client_opening_balances SET needs_approval = false",
        "DELETE FROM client_opening_balances",
        "UPDATE client_opening_balance_decisions SET decision = 'reject'",
        "DELETE FROM client_opening_balance_decisions",
        "UPDATE client_opening_balance_cancellations SET reason = 'autre motif'",
        "DELETE FROM client_opening_balance_cancellations",
    ):
        _refused(office, statement)
    for bad in (
        {},  # decided once
        {"decision": "confirm"},
        {"decision": "reject"},  # a refusal says why
        {"decision": "reject", "note": "  non "},
    ):
        _fails(
            office,
            ClientOpeningBalanceDecision(
                agency_id=office.agency_id, opening_id=opening.id,
                decision=bad.pop("decision", "approve"), decided_by_user_id=office.manager.id,
                **bad,
            ),
        )  # fmt: skip
    _fails(  # cancelled once
        office,
        ClientOpeningBalanceCancellation(
            agency_id=office.agency_id, opening_id=opening.id, reason="encore une fois",
            cancelled_by_user_id=office.manager.id,
        ),
    )  # fmt: skip
    other = _opening(office, client, needs_approval=False, created_by_user_id=office.manager.id)
    office.db.add(other)
    office.db.commit()
    _fails(  # a cancellation says why
        office,
        ClientOpeningBalanceCancellation(
            agency_id=office.agency_id, opening_id=other.id, reason="non",
            cancelled_by_user_id=office.manager.id,
        ),
    )  # fmt: skip

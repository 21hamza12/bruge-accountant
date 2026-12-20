"""Migration 0026: the platform owner (SQLite here; row-level security, the grants and the Postgres
trigger on a server are in tests/test_owner_rls.py, in CI). The Postgres SQL is also generated
offline and its names and policies checked."""

from __future__ import annotations

import io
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
from sqlalchemy.schema import CheckConstraint, ForeignKeyConstraint, UniqueConstraint

from app.db import Base
from app.db_roles import AGENCIES_BEFORE_0026, GRANTS
from app.models import (
    MAX_OWNER_NOTE,
    MIN_REASON_LENGTH,
    OWNER_DATE_FLOOR,
    OWNER_PAYMENT_METHODS,
    PHONE_E164_CHECK,
)
from tests.conftest import alembic_config, migrate

TABLES = ("platform_owners", "owner_sessions", "owner_payments", "owner_payment_cancellations")


def _is_postgres(url: str) -> bool:
    return make_url(url).get_backend_name() == "postgresql"


def _module() -> Any:
    revision = ScriptDirectory.from_config(alembic_config("sqlite://")).get_revision("0026")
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


def test_0026_follows_0025_and_is_the_head() -> None:
    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    revision = script.get_revision("0026")
    assert revision is not None and revision.down_revision == "0025"
    assert len(script.get_heads()) == 1


def test_grants_follow_the_design() -> None:
    assert GRANTS["platform_owners"] == "SELECT, UPDATE"  # never INSERT: the CLI creates owners
    assert GRANTS["owner_sessions"] == "SELECT, INSERT, UPDATE"
    assert GRANTS["owner_payments"] == "SELECT, INSERT"
    assert GRANTS["owner_payment_cancellations"] == "SELECT, INSERT"
    assert GRANTS["agencies"] == "SELECT, INSERT, UPDATE" and AGENCIES_BEFORE_0026 == "SELECT"


def test_the_frozen_copies_match_the_models() -> None:
    module = _module()
    assert ", ".join(f"'{m}'" for m in OWNER_PAYMENT_METHODS) == module.METHOD_VALUES
    assert module.MAX_NOTE == MAX_OWNER_NOTE and module.MIN_REASON == MIN_REASON_LENGTH
    assert module.DATE_FLOOR == OWNER_DATE_FLOOR and module.PHONE_E164 == PHONE_E164_CHECK
    assert tuple(module.TABLES) == TABLES


def test_up_and_down_on_sqlite(db_url: str) -> None:
    if _is_postgres(db_url):
        pytest.skip("SQLite objects")
    cfg = alembic_config(db_url)
    migrate(db_url, revision="0025")
    before = _objects(db_url)
    command.upgrade(cfg, "0026")
    added = _objects(db_url) - before
    assert set(TABLES) <= added and set(_module().SQLITE_TRIGGERS) <= added
    assert {"ix_owner_payments_agency_paid_on", "ix_owner_payments_request_key"} <= added
    columns = {c["name"] for c in inspect(create_engine(db_url)).get_columns("agencies")}
    assert "suspended_at" in columns
    command.downgrade(cfg, "0025")
    assert _objects(db_url) == before
    columns = {c["name"] for c in inspect(create_engine(db_url)).get_columns("agencies")}
    assert "suspended_at" not in columns
    command.upgrade(cfg, "0026")
    assert _objects(db_url) - before == added


def _shape(url: str, table: str) -> dict[str, Any]:
    engine = create_engine(url)
    try:
        insp = inspect(engine)
        return {
            "columns": {
                c["name"]: (c["nullable"], str(c["type"]).upper(), str(c["default"]))
                for c in insp.get_columns(table)
            },
            "pk": insp.get_pk_constraint(table)["constrained_columns"],
            "unique": sorted(
                (str(u["name"]), u["column_names"]) for u in insp.get_unique_constraints(table)
            ),
            "indexes": {
                i["name"]: (i["column_names"], i["unique"]) for i in insp.get_indexes(table)
            },
            "foreign_keys": sorted(
                (str(fk["name"]), fk["constrained_columns"], fk["referred_table"])
                for fk in insp.get_foreign_keys(table)
            ),
            "checks": sorted(
                (str(c["name"]), " ".join(str(c["sqltext"]).split()))
                for c in insp.get_check_constraints(table)
            ),
        }
    finally:
        engine.dispose()


@pytest.mark.parametrize("table", [*TABLES, "agencies"])
def test_the_migrated_tables_match_the_models(db_url: str, tmp_path: Path, table: str) -> None:
    if _is_postgres(db_url):
        pytest.skip("compared on SQLite")
    migrate(db_url)
    model_url = f"sqlite:///{tmp_path / 'model.db'}"
    model_engine = create_engine(model_url)
    Base.metadata.create_all(model_engine)
    model_engine.dispose()
    migrated, model = _shape(db_url, table), _shape(model_url, table)
    # agencies: only its columns (its slug CHECK of 0004 exists on Postgres only, before 0026)
    for part in ("columns",) if table == "agencies" else tuple(model):
        assert migrated[part] == model[part], (table, part)


def test_the_postgres_statements_use_the_models_names_and_the_owner_policies() -> None:
    sql = _postgres_sql()
    for name in TABLES:
        table = Base.metadata.tables[name]
        assert f"CREATE TABLE {name} (" in sql
        for constraint in table.constraints:
            if isinstance(constraint, CheckConstraint | ForeignKeyConstraint | UniqueConstraint):
                stored = postgresql.dialect().identifier_preparer.format_constraint(constraint)  # type: ignore[no-untyped-call]
                assert f"CONSTRAINT {stored} " in sql, stored
        assert f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY" in sql
        assert f"ck_{name}_ck_" not in sql
    assert "ALTER TABLE agencies ADD COLUMN suspended_at TIMESTAMP WITH TIME ZONE" in sql
    assert "app_current_agency_id()" not in sql  # no agency policy on any owner table
    assert "CREATE POLICY owner_only_update ON agencies AS RESTRICTIVE FOR UPDATE" in sql
    for read in ("agencies", "users", "user_sessions"):
        assert f"CREATE POLICY owner_read ON {read} FOR SELECT" in sql
    for business in ("sales", "tickets", "clients", "partners", "client_invoices"):
        assert f" ON {business} " not in sql, business
    assert "FOR DELETE" not in sql and "INSERT INTO" not in sql
    assert "NO FORCE" not in sql and "DISABLE ROW LEVEL SECURITY" not in sql
    for ledger in ("owner_payments", "owner_payment_cancellations"):
        assert f"CREATE TRIGGER trg_{ledger}_append_only BEFORE UPDATE OR DELETE ON {ledger}" in sql
    assert "SET search_path = pg_catalog, public, pg_temp" in sql
    assert _module().APP_ROLE_INSERT_POLICY == "owner_only_insert"

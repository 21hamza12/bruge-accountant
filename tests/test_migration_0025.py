"""Migration 0025: the weekly advice of the AI (SQLite here; row-level security and the grants on a
server are in tests/test_rls.py, in CI). The Postgres SQL is also generated offline and its names
checked. Numbered 0025 while 0024 (client opening balances) is written on another branch: its
``down_revision`` is set to 0024 when both are merged."""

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
from sqlalchemy.orm import Session
from sqlalchemy.schema import CheckConstraint, ForeignKeyConstraint, UniqueConstraint

from app.db import Base, make_engine, make_session_factory
from app.db_roles import GRANTS
from app.models import (
    WEEKLY_ADVICE_ATTEMPTS,
    WEEKLY_ADVICE_DATE_FLOOR,
    WEEKLY_ADVICE_MAX_TEXT,
    WeeklyAdvice,
)
from app.tenancy import rebind_tenant
from tests.conftest import alembic_config, migrate
from tests.web_support import seed

TABLE = "weekly_advice"
MONDAY = date(2026, 10, 5)


def _is_postgres(url: str) -> bool:
    return make_url(url).get_backend_name() == "postgresql"


def _module() -> Any:
    revision = ScriptDirectory.from_config(alembic_config("sqlite://")).get_revision("0025")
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


def test_0025_is_the_head() -> None:
    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    revision = script.get_revision("0025")
    assert revision is not None and revision.down_revision in ("0023", "0024")
    assert script.get_heads() == ["0025"]


def test_grants_follow_the_design() -> None:
    assert GRANTS[TABLE] == "SELECT, INSERT"


def test_the_frozen_copies_match_the_models() -> None:
    module = _module()
    assert module.MAX_TEXT == WEEKLY_ADVICE_MAX_TEXT
    assert module.ATTEMPTS == WEEKLY_ADVICE_ATTEMPTS
    assert module.DATE_FLOOR == WEEKLY_ADVICE_DATE_FLOOR
    assert tuple(module.TABLES) == (TABLE,)


def test_up_and_down_on_sqlite(db_url: str) -> None:
    if _is_postgres(db_url):
        pytest.skip("SQLite objects")
    cfg = alembic_config(db_url)
    previous = _module().down_revision
    migrate(db_url, revision=previous)
    before = _objects(db_url)
    command.upgrade(cfg, "0025")
    added = _objects(db_url) - before
    assert TABLE in added and set(_module().SQLITE_TRIGGERS) <= added
    command.downgrade(cfg, previous)
    assert _objects(db_url) == before
    command.upgrade(cfg, "0025")
    assert _objects(db_url) - before == added


def _shape(url: str) -> dict[str, Any]:
    engine = create_engine(url)
    try:
        insp = inspect(engine)
        return {
            "columns": {
                c["name"]: (c["nullable"], str(c["type"]).upper(), str(c["default"]))
                for c in insp.get_columns(TABLE)
            },
            "pk": insp.get_pk_constraint(TABLE)["constrained_columns"],
            "unique": sorted(
                (str(u["name"]), u["column_names"]) for u in insp.get_unique_constraints(TABLE)
            ),
            "indexes": {
                i["name"]: (i["column_names"], i["unique"]) for i in insp.get_indexes(TABLE)
            },
            "foreign_keys": sorted(
                (str(fk["name"]), fk["constrained_columns"], fk["referred_table"])
                for fk in insp.get_foreign_keys(TABLE)
            ),
            "checks": sorted(
                (str(c["name"]), " ".join(str(c["sqltext"]).split()))
                for c in insp.get_check_constraints(TABLE)
            ),
        }
    finally:
        engine.dispose()


def test_the_migrated_table_matches_the_model(db_url: str, tmp_path: Path) -> None:
    if _is_postgres(db_url):
        pytest.skip("compared on SQLite")
    migrate(db_url)
    model_url = f"sqlite:///{tmp_path / 'model.db'}"
    model_engine = create_engine(model_url)
    Base.metadata.create_all(model_engine)
    model_engine.dispose()
    migrated, model = _shape(db_url), _shape(model_url)
    for part in model:
        assert migrated[part] == model[part], part


def test_the_postgres_statements_use_the_models_names() -> None:
    sql = _postgres_sql()
    table = Base.metadata.tables[TABLE]
    assert f"CREATE TABLE {TABLE} (" in sql
    for constraint in table.constraints:
        if isinstance(constraint, CheckConstraint | ForeignKeyConstraint | UniqueConstraint):
            stored = postgresql.dialect().identifier_preparer.format_constraint(constraint)  # type: ignore[no-untyped-call]
            assert f"CONSTRAINT {stored} " in sql, stored
    assert f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY" in sql
    assert f"CREATE POLICY tenant_read ON {TABLE} " in sql
    assert f"CREATE POLICY tenant_insert ON {TABLE} " in sql
    assert f"ck_{TABLE}_ck_" not in sql
    assert "tenant_update" not in sql and "FOR DELETE" not in sql and "INSERT INTO" not in sql
    assert f"CREATE TRIGGER trg_{TABLE}_append_only BEFORE UPDATE OR DELETE ON {TABLE}" in sql
    assert "SET search_path = pg_catalog, public, pg_temp" in sql


@pytest.fixture
def office(db_url: str) -> Any:
    migrate(db_url)
    seeded = seed(db_url)
    engine = make_engine(db_url)
    with make_session_factory(engine)() as s:
        rebind_tenant(s, seeded.agency_a)
        yield s, seeded
    engine.dispose()


def _advice(seeded: Any, **kw: Any) -> WeeklyAdvice:
    fields: dict[str, Any] = {
        "agency_id": seeded.agency_a, "week_start": MONDAY, "attempt": 1, "text": "Conseil.",
        "provisional": False, "model": "claude-haiku-5-5", "created_by_user_id": seeded.manager_a,
        **kw,
    }  # fmt: skip
    return WeeklyAdvice(**fields)


@pytest.mark.parametrize(
    "bad",
    [
        {"attempt": 0},
        {"attempt": WEEKLY_ADVICE_ATTEMPTS + 1},
        {"text": ""},
        {"text": "x" * (WEEKLY_ADVICE_MAX_TEXT + 1)},
        {"week_start": date(2019, 12, 30)},
        {"attempt": 1, "text": "Le même essai."},  # one row per agency, week and attempt
    ],
    ids=str,
)
def test_the_checks(office: Any, bad: dict[str, Any]) -> None:
    s, seeded = office
    s.add(_advice(seeded))
    s.commit()
    s.add(_advice(seeded, **{"attempt": 2, **bad}))
    with pytest.raises(IntegrityError):
        s.commit()


def _refused(s: Session, agency_id: int, statement: str) -> None:
    """The statement changes nothing: SQLite's triggers refuse it; on Postgres a table with no
    UPDATE or DELETE policy hides every row from it, so it touches no row at all."""
    try:
        done = s.execute(text(statement))
    except (IntegrityError, ProgrammingError):
        touched = None
    else:
        touched = done.rowcount  # type: ignore[attr-defined]
    s.rollback()
    rebind_tenant(s, agency_id)
    if touched is not None:
        assert _is_postgres(str(s.get_bind().engine.url)), statement
        assert touched == 0, statement


def test_the_advice_is_append_only(office: Any) -> None:
    s, seeded = office
    s.add(_advice(seeded))
    s.commit()
    for statement in (
        "UPDATE weekly_advice SET text = 'Autre conseil.'",
        "UPDATE weekly_advice SET attempt = 2",
        "DELETE FROM weekly_advice",
    ):
        _refused(s, seeded.agency_a, statement)
    assert s.execute(text("SELECT text FROM weekly_advice")).scalars().all() == ["Conseil."]

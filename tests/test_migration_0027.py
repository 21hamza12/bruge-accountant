"""Migration 0027: ``agencies.direct_label`` (SQLite here; the Postgres SQL is generated offline
and checked: one ALTER, no policy, grant or row-level-security change)."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.db import Base
from app.models import MAX_DIRECT_LABEL, Agency
from tests.conftest import alembic_config, migrate
from tests.rls_support import create_agency_at_any_revision


def _is_postgres(url: str) -> bool:
    return make_url(url).get_backend_name() == "postgresql"


def _module() -> Any:
    revision = ScriptDirectory.from_config(alembic_config("sqlite://")).get_revision("0027")
    assert revision is not None
    return revision.module


def _columns(url: str) -> dict[str, Any]:
    engine = create_engine(url)
    try:
        return {c["name"]: c for c in inspect(engine).get_columns("agencies")}
    finally:
        engine.dispose()


def test_0027_follows_0026_and_is_the_head() -> None:
    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    revision = script.get_revision("0027")
    assert revision is not None and revision.down_revision == "0026"
    assert script.get_heads() == ["0027"]


def test_the_frozen_copy_matches_the_model() -> None:
    assert _module().MAX_LABEL == MAX_DIRECT_LABEL
    column = Base.metadata.tables["agencies"].c.direct_label
    assert column.nullable and column.server_default is None
    assert column.type.length == MAX_DIRECT_LABEL  # type: ignore[attr-defined]


def test_up_and_down_on_sqlite_keep_the_agencies(db_url: str) -> None:
    if _is_postgres(db_url):
        pytest.skip("SQLite objects")
    cfg = alembic_config(db_url)
    migrate(db_url, revision="0026")
    engine = create_engine(db_url)
    try:
        with Session(engine) as s:
            agency_id = create_agency_at_any_revision(s, "agence-old", "Agence Old")
        assert "direct_label" not in _columns(db_url)
        command.upgrade(cfg, "0027")
        column = _columns(db_url)["direct_label"]
        assert column["nullable"] and column["default"] is None
        assert "VARCHAR(20)" in str(column["type"]).upper()
        with Session(engine) as s:
            agency = s.scalars(select(Agency).where(Agency.id == agency_id)).one()
            assert agency.direct_label is None and agency.sale_label == "BRUGE"  # NULL = BRUGE
            agency.direct_label = "SAHEL"
            s.commit()
        command.downgrade(cfg, "0026")
        assert "direct_label" not in _columns(db_url)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT slug FROM agencies")).scalars().all() == ["agence-old"]
        command.upgrade(cfg, "0027")
        with Session(engine) as s:
            agency = s.scalars(select(Agency).where(Agency.id == agency_id)).one()
            assert agency.direct_label is None  # the downgrade forgot it, as documented
    finally:
        engine.dispose()


def test_the_postgres_statements_are_one_alter_and_nothing_else() -> None:
    module = _module()
    out = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": out, "target_metadata": Base.metadata},
    )
    with Operations.context(context):
        module._add_column()
    sql = out.getvalue()
    assert "ALTER TABLE agencies ADD COLUMN direct_label VARCHAR(20)" in sql
    assert "NOT NULL" not in sql and "DEFAULT" not in sql
    for forbidden in ("POLICY", "GRANT", "REVOKE", "ROW LEVEL SECURITY", "UPDATE ", "INSERT "):
        assert forbidden not in sql, forbidden
    source = Path(module.__file__).read_text(encoding="utf-8")
    for forbidden in ("POLICY", "GRANT", "REVOKE", "ROW LEVEL SECURITY", "apply_grants"):
        assert forbidden not in source.split('"""', 2)[2], forbidden

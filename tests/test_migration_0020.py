"""Migration 0020: the answer ``not_a_sale`` (decision 27) is allowed in ``flag_decisions``, as an
agent's answer that needs a reason. SQLite here (the table is rebuilt, its indexes and its
append-only triggers with it); on a server, in CI, the same tests run against Postgres's CHECKs."""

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
from sqlalchemy.exc import IntegrityError

from app.db import Base
from app.db_roles import GRANTS
from tests.conftest import alembic_config, migrate
from tests.test_migration_0013 import (
    _add,
    _is_postgres,
    _scalar_for,
    _shape,
    _world,
    decision,
)

NAMES = {
    "ck_flag_decisions_choice",
    "ck_flag_decisions_stage_matches_choice",
    "ck_flag_decisions_reason_required",
}


def _sqlite_objects(url: str) -> set[str]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT name FROM sqlite_master WHERE tbl_name = 'flag_decisions'")
            )
            return {str(n) for n in rows.scalars()}
    finally:
        engine.dispose()


def _checks(url: str) -> dict[str, str]:
    engine = create_engine(url)
    try:
        return {
            str(c["name"]): " ".join(str(c["sqltext"]).split())
            for c in inspect(engine).get_check_constraints("flag_decisions")
        }
    finally:
        engine.dispose()


def test_0020_follows_0019() -> None:
    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    revision = script.get_revision("0020")
    assert revision is not None and revision.down_revision == "0019"
    assert len(script.get_heads()) == 1  # 0021 is the head now: see test_migration_0021


def test_grants_are_unchanged() -> None:
    assert GRANTS["flag_decisions"] == "SELECT, INSERT"
    assert GRANTS["comparison_flags"] == "SELECT, INSERT, UPDATE"


def test_up_and_down_on_sqlite_keep_the_indexes_and_triggers(db_url: str) -> None:
    if _is_postgres(db_url):
        pytest.skip("SQLite objects")
    cfg = alembic_config(db_url)
    migrate(db_url, revision="0019")
    objects = _sqlite_objects(db_url)
    assert {
        "flag_decisions",
        "ix_flag_decisions_agency_flag",
        "ix_flag_decisions_agency_actor",
        "trg_flag_decisions_no_update",
        "trg_flag_decisions_no_delete",
    } <= objects
    w = _world(db_url)
    _add(w, w.a, decision(w))  # a row from before: it must survive the rebuild
    command.upgrade(cfg, "0020")
    assert _sqlite_objects(db_url) == objects
    assert "not_a_sale" in _checks(db_url)["ck_flag_decisions_choice"]
    assert _scalar_for(w, "SELECT reason FROM flag_decisions") == "Tarif négocié"
    command.downgrade(cfg, "0019")
    assert _sqlite_objects(db_url) == objects
    assert "not_a_sale" not in _checks(db_url)["ck_flag_decisions_choice"]
    assert _scalar_for(w, "SELECT count(*) FROM flag_decisions") == 1
    command.upgrade(cfg, "0020")
    assert set(_checks(db_url)) >= NAMES


def test_the_downgrade_refuses_while_a_not_a_sale_answer_exists(db_url: str) -> None:
    migrate(db_url)
    w = _world(db_url)
    _add(w, w.a, decision(w, choice="not_a_sale", reason="Billet jamais payé"))
    with pytest.raises(Exception, match="not_a_sale|ck_flag_decisions_choice"):
        command.downgrade(alembic_config(db_url), "0019")


def test_the_migrated_table_matches_the_models(db_url: str, tmp_path: Path) -> None:
    if _is_postgres(db_url):
        pytest.skip("compared on SQLite")
    migrate(db_url)
    model_url = f"sqlite:///{tmp_path / 'model.db'}"
    model_engine = create_engine(model_url)
    Base.metadata.create_all(model_engine)
    model_engine.dispose()
    migrated, model = _shape(db_url), _shape(model_url)
    assert len(migrated["flag_decisions"]["checks"]) == 4
    for part in model["flag_decisions"]:
        assert migrated["flag_decisions"][part] == model["flag_decisions"][part], part


def test_the_postgres_statements_use_the_stored_names() -> None:
    """Without a server: a name prefixed twice by the naming convention breaks the upgrade."""
    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    revision = script.get_revision("0020")
    assert revision is not None
    module = revision.module
    out = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": out, "target_metadata": Base.metadata},
    )
    with Operations.context(context):
        module._postgres(
            module._checks(module.OLD_AGENT, module.OLD_REASON),
            module._checks(module.NEW_AGENT, module.NEW_REASON),
        )
    sql = out.getvalue()
    for name in NAMES:
        assert f"DROP CONSTRAINT {name};" in sql
        assert f"ADD CONSTRAINT {name} CHECK" in sql
    assert "ck_flag_decisions_ck_" not in sql


def test_postgres_has_the_checks(db_url: str) -> None:
    if not _is_postgres(db_url):
        pytest.skip("Postgres CHECKs (CI)")
    migrate(db_url)
    checks = _checks(db_url)
    assert set(checks) >= NAMES
    assert "not_a_sale" in checks["ck_flag_decisions_choice"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"choice": "not_a_sale", "reason": None},
        {"choice": "not_a_sale", "reason": "ok"},
        {"choice": "not_a_sale", "reason": "     "},
        {"stage": "validator", "choice": "not_a_sale", "reason": "Billet jamais payé"},
        {"choice": "not_a_sal", "reason": "Billet jamais payé"},
    ],
    ids=lambda o: ",".join(f"{k}={v}" for k, v in o.items()),
)
def test_the_checks_refuse_a_bad_not_a_sale(db_url: str, overrides: dict[str, Any]) -> None:
    migrate(db_url)
    w = _world(db_url)
    with pytest.raises(IntegrityError):
        _add(w, w.a, decision(w, **overrides))


def test_a_not_a_sale_answer_with_a_reason_is_accepted(db_url: str) -> None:
    migrate(db_url)
    w = _world(db_url)
    _add(w, w.a, decision(w, choice="not_a_sale", reason="Billet jamais payé"))
    assert _scalar_for(w, "SELECT choice FROM flag_decisions") == "not_a_sale"


def test_the_model_schema_has_the_same_rules(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'model.db'}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    w = _world(url)
    with pytest.raises(IntegrityError):
        _add(w, w.a, decision(w, choice="not_a_sale", reason=None))
    _add(w, w.a, decision(w, choice="not_a_sale", reason="Billet jamais payé"))

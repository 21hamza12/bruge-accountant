"""Migration 0021: ``clients``, ``client_merges`` and ``sale_clients`` (SQLite here; row-level
security, grants and the trigger on a server are in tests/test_rls.py, in CI). The Postgres SQL is
also generated offline and its names checked: a name prefixed twice does not show on SQLite."""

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
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CheckConstraint, ForeignKeyConstraint, UniqueConstraint

from app.db import Base, make_engine, make_session_factory
from app.db_roles import GRANTS
from app.models import (
    ALIAS_ACTIONS,
    LINK_REASONS,
    LINK_STATUSES,
    PHONE_E164_CHECK,
    Client,
    ClientAlias,
    ClientAliasEvent,
    ClientMerge,
    SaleClient,
)
from app.tenancy import rebind_tenant
from tests.client_support import Office
from tests.conftest import alembic_config, migrate

TABLES = (
    "clients", "client_merges", "client_aliases", "sale_clients", "sale_client_events",
    "client_alias_events",
)  # fmt: skip


def _is_postgres(url: str) -> bool:
    return make_url(url).get_backend_name() == "postgresql"


def _module() -> Any:
    revision = ScriptDirectory.from_config(alembic_config("sqlite://")).get_revision("0021")
    assert revision is not None
    return revision.module


def _postgres_sql() -> str:
    """What the migration sends to Postgres, without a server."""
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


def test_0021_follows_0020() -> None:
    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    revision = script.get_revision("0021")
    assert revision is not None and revision.down_revision == "0020"
    assert len(script.get_heads()) == 1  # 0022 is the head now: see test_migration_0022


def test_grants_follow_the_design() -> None:
    assert GRANTS["clients"] == GRANTS["sale_clients"] == "SELECT, INSERT, UPDATE"
    assert GRANTS["client_merges"] == GRANTS["sale_client_events"] == "SELECT, INSERT"
    assert GRANTS["client_alias_events"] == "SELECT, INSERT"
    assert GRANTS["client_aliases"] == "SELECT, INSERT, UPDATE"


def test_the_frozen_copies_match_the_models() -> None:
    module = _module()
    assert module.PHONE_CHECK == PHONE_E164_CHECK
    assert ", ".join(f"'{s}'" for s in LINK_STATUSES) == module.STATUSES
    assert ", ".join(f"'{s}'" for s in LINK_REASONS) == module.REASONS
    assert ", ".join(f"'{s}'" for s in ALIAS_ACTIONS) == module.ACTIONS
    assert tuple(module.TABLES) == TABLES


def test_up_and_down_on_sqlite(db_url: str) -> None:
    if _is_postgres(db_url):
        pytest.skip("SQLite objects")
    cfg = alembic_config(db_url)
    migrate(db_url, revision="0020")
    before = _objects(db_url)
    command.upgrade(cfg, "0021")
    added = _objects(db_url) - before
    assert set(TABLES) <= added and set(_module().SQLITE_TRIGGERS) <= added
    command.downgrade(cfg, "0020")
    assert _objects(db_url) == before
    command.upgrade(cfg, "0021")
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
        for index in table.indexes:
            assert f"INDEX {index.name} ON {name} " in sql, index.name
        assert f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY" in sql
        assert f"CREATE POLICY tenant_read ON {name} " in sql
        assert f"CREATE POLICY tenant_insert ON {name} " in sql
        assert f"ck_{name}_ck_" not in sql
    assert "CREATE POLICY tenant_update ON client_merges" not in sql
    assert "CREATE POLICY tenant_update ON sale_client_events" not in sql
    assert "CREATE POLICY tenant_update ON client_alias_events" not in sql
    assert "WHERE phone IS NOT NULL AND retired_at IS NULL" in sql
    assert "WHERE phone IS NULL AND retired_at IS NULL" in sql
    assert "WHERE phone IS NOT NULL AND merged_into_id IS NULL" in sql
    assert "FOR DELETE" not in sql and "INSERT INTO" not in sql  # no sale is read or copied


@pytest.fixture
def office(db_url: str) -> Any:
    migrate(db_url)
    engine = make_engine(db_url)
    with make_session_factory(engine)() as s:
        yield Office(s)
    engine.dispose()


def client(w: Office, seq: int = 50, **kw: Any) -> Client:
    fields: dict[str, Any] = {
        "agency_id": w.agency_id, "seq": seq, "code": f"CU2612-{seq:04d}", "name": "Alpha",
        "name_key": "alpha", **kw,
    }  # fmt: skip
    return Client(**fields)


@pytest.mark.parametrize(
    "bad",
    [
        {"seq": 0, "code": "CU2612-0000"},
        {"code": "IN2612-0001"},
        {"code": "CU1"},
        {"name": "  "},
        {"name_key": ""},
        {"phone": "30000001"},
        {"request_key": ""},
        {"seq": 1},
        {"code": "CU2612-0001"},
        {"phone": "+22230000001"},
    ],
    ids=str,
)
def test_the_client_checks(office: Office, bad: dict[str, Any]) -> None:
    office.db.add(client(office, 1, phone="+22230000001"))
    office.db.commit()
    office.db.add(client(office, **{"seq": 2, **bad}))
    with pytest.raises(IntegrityError):
        office.db.commit()


@pytest.mark.parametrize(
    "bad",
    [
        {"status": "weird"},
        {"status": "linked"},
        {"status": "no_name", "client_id": "client"},
        {"status": "no_name", "chosen_by_user_id": "user"},
        {"status": "no_name", "sale_version": -1},
        {"status": "linked", "client_id": "client", "former_client_id": "client"},
    ],
    ids=str,
)
def test_the_link_checks(office: Office, bad: dict[str, Any]) -> None:
    sale = office.sell("Alpha")
    made = client(office)
    office.db.add(made)
    office.db.commit()
    real = {"client": made.id, "user": office.manager.id}
    fields = {k: real.get(v, v) if isinstance(v, str) else v for k, v in bad.items()}
    office.db.add(
        SaleClient(**{"agency_id": office.agency_id, "sale_id": sale, "sale_version": 1, **fields})
    )
    with pytest.raises(IntegrityError):
        office.db.commit()


def test_a_client_keeps_its_code_stays_merged_and_is_never_deleted(office: Office) -> None:
    kept, gone = client(office, 1), client(office, 2)
    office.db.add_all([kept, gone])
    office.db.commit()
    gone.merged_into_id = kept.id
    office.db.add(
        ClientMerge(
            agency_id=office.agency_id, merged_client_id=gone.id, kept_client_id=kept.id,
            merged_by_user_id=office.manager.id,
        )
    )  # fmt: skip
    office.db.commit()
    statements = [
        "UPDATE clients SET code = 'CU2612-0009'",
        "UPDATE clients SET merged_into_id = NULL",
    ]
    if not _is_postgres(str(office.db.get_bind().engine.url)):
        statements += [
            "DELETE FROM clients",
            "DELETE FROM client_merges",
            "UPDATE client_merges SET id = 9",
        ]
    for statement in statements:
        with pytest.raises(IntegrityError):
            office.db.execute(text(statement))
        office.db.rollback()
        rebind_tenant(office.db, office.agency_id)
    into_merged = text("UPDATE clients SET merged_into_id = :gone WHERE id = :kept")
    with pytest.raises(IntegrityError):  # a merge into a client that is itself merged
        office.db.execute(into_merged, {"gone": gone.id, "kept": kept.id})
    office.db.rollback()
    rebind_tenant(office.db, office.agency_id)
    assert len(office.db.scalars(select(Client.id)).all()) == 2


def test_a_remembered_name_is_only_retired_once_and_its_history_kept(office: Office) -> None:
    made = client(office)
    office.db.add(made)
    office.db.commit()
    by = office.manager.id
    pair = ClientAlias(
        agency_id=office.agency_id, client_id=made.id, name="Alpha Bis", name_key="alpha bis",
        phone="+22230000001", confirmed_by_user_id=by,
    )  # fmt: skip
    office.db.add(pair)
    office.db.commit()
    office.db.add(
        ClientAliasEvent(
            agency_id=office.agency_id, alias_id=pair.id, client_id=made.id,
            action="remembered", by_user_id=by,
        )
    )  # fmt: skip
    office.db.commit()
    twin = {"name": "Alpha Bis", "name_key": "alpha bis", "phone": "+22230000001"}
    office.db.add(
        ClientAlias(agency_id=office.agency_id, client_id=made.id, confirmed_by_user_id=by, **twin)
    )
    with pytest.raises(IntegrityError):  # one live pair per name and phone
        office.db.commit()
    office.db.rollback()
    rebind_tenant(office.db, office.agency_id)
    postgres = _is_postgres(str(office.db.get_bind().engine.url))
    statements = [
        "UPDATE client_aliases SET name_key = 'autre'",
        "UPDATE client_aliases SET phone = NULL",
        "UPDATE client_aliases SET retired_at = CURRENT_TIMESTAMP",  # by nobody
    ]
    if not postgres:
        statements += [
            "DELETE FROM client_aliases",
            "DELETE FROM client_alias_events",
            "UPDATE client_alias_events SET action = 'forgotten'",
        ]
    for statement in statements:
        with pytest.raises(IntegrityError):
            office.db.execute(text(statement))
        office.db.rollback()
        rebind_tenant(office.db, office.agency_id)
    retire = text(
        "UPDATE client_aliases SET retired_at = CURRENT_TIMESTAMP, retired_by_user_id = :by"
    )
    office.db.execute(retire, {"by": by})
    office.db.commit()
    with pytest.raises(IntegrityError):  # retired once, for good
        office.db.execute(
            text("UPDATE client_aliases SET retired_at = NULL, retired_by_user_id = NULL")
        )
    office.db.rollback()
    rebind_tenant(office.db, office.agency_id)
    office.db.add(
        ClientAlias(agency_id=office.agency_id, client_id=made.id, confirmed_by_user_id=by, **twin)
    )
    office.db.commit()  # the pair may be remembered again once the old one is retired

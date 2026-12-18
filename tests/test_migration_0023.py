"""Migration 0023: the client invoices (SQLite here; row-level security, the grants and the
Postgres triggers on a server are in tests/test_rls.py and tests/test_client_invoices_postgres.py,
in CI). The Postgres SQL is also generated offline and its names checked."""

from __future__ import annotations

import io
from datetime import timedelta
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
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.schema import CheckConstraint, ForeignKeyConstraint, UniqueConstraint

from app.db import Base, make_engine, make_session_factory
from app.db_roles import GRANTS
from app.models import (
    CLIENT_CREDIT_NOTE_PREFIX,
    CLIENT_DATE_FLOOR,
    CLIENT_DECISIONS,
    CLIENT_INVOICE_PREFIX,
    INVOICE_RELEASE_REASONS,
    MAX_CLIENT_NAME,
    MIN_REASON_LENGTH,
    ClientCreditNote,
    ClientCreditNoteDecision,
    ClientCreditNoteRequest,
    ClientInvoice,
    ClientInvoiceLine,
    ClientInvoiceSale,
)
from app.tenancy import rebind_tenant
from tests.client_support import NOW, P1, Office
from tests.conftest import alembic_config, migrate

TABLES = (
    "client_invoices", "client_invoice_lines", "client_invoice_sales",
    "client_credit_note_requests", "client_credit_note_decisions", "client_credit_notes",
)  # fmt: skip
APPEND_ONLY = tuple(t for t in TABLES if t != "client_invoice_sales")


def _is_postgres(url: str) -> bool:
    return make_url(url).get_backend_name() == "postgresql"


def _module() -> Any:
    revision = ScriptDirectory.from_config(alembic_config("sqlite://")).get_revision("0023")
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


def test_0023_follows_0022() -> None:
    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    revision = script.get_revision("0023")
    assert revision is not None and revision.down_revision == "0022"
    assert len(script.get_heads()) == 1  # a newer migration is the head: see its own test


def test_grants_follow_the_design() -> None:
    for table in APPEND_ONLY:
        assert GRANTS[table] == "SELECT, INSERT", table
    assert GRANTS["client_invoice_sales"] == "SELECT, INSERT, UPDATE"


def test_the_frozen_copies_match_the_models() -> None:
    module = _module()
    assert module.INVOICE_PREFIX == CLIENT_INVOICE_PREFIX
    assert module.CREDIT_NOTE_PREFIX == CLIENT_CREDIT_NOTE_PREFIX
    assert ", ".join(f"'{r}'" for r in INVOICE_RELEASE_REASONS) == module.RELEASE_REASONS
    assert ", ".join(f"'{d}'" for d in CLIENT_DECISIONS) == module.DECISION_VALUES
    assert module.MIN_REASON == MIN_REASON_LENGTH and module.DATE_FLOOR == CLIENT_DATE_FLOOR
    assert module.MAX_NAME == MAX_CLIENT_NAME
    assert tuple(module.TABLES) == TABLES


def test_up_and_down_on_sqlite(db_url: str) -> None:
    if _is_postgres(db_url):
        pytest.skip("SQLite objects")
    cfg = alembic_config(db_url)
    migrate(db_url, revision="0022")
    before = _objects(db_url)
    command.upgrade(cfg, "0023")
    added = _objects(db_url) - before
    assert set(TABLES) <= added and set(_module().SQLITE_TRIGGERS) <= added
    command.downgrade(cfg, "0022")
    assert _objects(db_url) == before
    command.upgrade(cfg, "0023")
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
    for name in APPEND_ONLY:
        assert f"CREATE POLICY tenant_update ON {name}" not in sql
        assert f"CREATE TRIGGER trg_{name}_append_only BEFORE UPDATE OR DELETE ON {name}" in sql
    assert "CREATE POLICY tenant_update ON client_invoice_sales" in sql
    assert "WHERE released_at IS NULL" in sql
    assert "SET search_path = pg_catalog, public, pg_temp" in sql
    assert "FOR DELETE" not in sql and "INSERT INTO" not in sql


@pytest.fixture
def office(db_url: str) -> Any:
    migrate(db_url)
    engine = make_engine(db_url)
    with make_session_factory(engine)() as s:
        yield Office(s)
    engine.dispose()


def _invoice(w: Office, client_id: int, seq: int = 1, **kw: Any) -> ClientInvoice:
    fields: dict[str, Any] = {
        "agency_id": w.agency_id, "seq": seq, "number": f"FA2612-{seq:04d}",
        "client_id": client_id, "issued_on": NOW.date(), "due_on": NOW.date() + timedelta(15),
        "total": 1000, "paid": 0, "remaining": 1000, "client_name": "Alpha Test",
        "client_code": "CU2612-0001", "agency_block": {"name": "Agence"},
        "created_by_user_id": w.accountant.id, **kw,
    }  # fmt: skip
    return ClientInvoice(**fields)


def _linked(w: Office) -> tuple[int, int]:
    sale = w.sell("Alpha Test", P1)
    assert w.sweep() == 0
    client = w.client_of(sale)
    assert client is not None
    return sale, client.id


@pytest.mark.parametrize(
    "bad",
    [
        {"seq": 0},
        {"number": "RG2612-0002"},
        {"total": 0, "remaining": 0},
        {"paid": 100},  # 100 + 1 000 is not the total
        {"paid": 1000, "remaining": 0},  # an invoice always asks for something
        {"due_on": NOW.date()},
        {"issued_on": NOW.date().replace(year=2019), "due_on": NOW.date().replace(year=2019)},
        {"client_name": " "},
        {"request_key": ""},
        {"seq": 1, "number": "FA2612-0009"},
        {"number": "FA2612-0001"},
    ],
    ids=str,
)
def test_the_invoice_checks(office: Office, bad: dict[str, Any]) -> None:
    _sale, client = _linked(office)
    office.db.add(_invoice(office, client))
    office.db.commit()
    office.db.add(_invoice(office, client, **{"seq": 2, "number": "FA2612-0002", **bad}))
    with pytest.raises(IntegrityError):
        office.db.commit()


def _line(w: Office, invoice_id: int, sale_id: int, **kw: Any) -> ClientInvoiceLine:
    fields: dict[str, Any] = {
        "agency_id": w.agency_id, "invoice_id": invoice_id, "position": 1, "sale_id": sale_id,
        "sale_version": 1, "sale_day": NOW.date(), "first_of_sale": True,
        "doc_number": "3940000001", "pax_name": "SYNTH/PAX", "rloc": "ABC123", "amount": 1000,
        "paid": 0, "remaining": 1000, **kw,
    }  # fmt: skip
    return ClientInvoiceLine(**fields)


@pytest.mark.parametrize(
    "bad",
    [
        {"position": 0},
        {"sale_version": 0},
        {"paid": -1, "remaining": 1001},
        {"paid": 10},
        {"first_of_sale": False},  # the price is on the first ticket only
    ],
    ids=str,
)
def test_the_line_checks(office: Office, bad: dict[str, Any]) -> None:
    sale, client = _linked(office)
    invoice = _invoice(office, client)
    office.db.add(invoice)
    office.db.commit()
    office.db.add(_line(office, invoice.id, sale, **bad))
    with pytest.raises(IntegrityError):
        office.db.commit()


def _refused(office: Office, statement: str) -> None:
    """The statement changes nothing. SQLite's triggers refuse it. On Postgres a table with no
    UPDATE or DELETE policy hides every row from the statement before its trigger is reached,
    so it touches no row at all; where a policy lets the row through, the trigger refuses."""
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


def test_invoices_and_credit_notes_are_append_only(office: Office) -> None:
    sale, client = _linked(office)
    invoice = _invoice(office, client)
    office.db.add(invoice)
    office.db.commit()
    request = ClientCreditNoteRequest(
        agency_id=office.agency_id, invoice_id=invoice.id, reason="prix faux",
        needs_approval=True, created_by_user_id=office.accountant.id,
    )  # fmt: skip
    office.db.add_all([_line(office, invoice.id, sale), request])
    office.db.commit()
    office.db.add_all(
        [
            ClientCreditNoteDecision(
                agency_id=office.agency_id, request_id=request.id, decision="approve",
                decided_by_user_id=office.manager.id,
            ),
            ClientCreditNote(
                agency_id=office.agency_id, seq=1, number="AV2612-0001", invoice_id=invoice.id,
                request_id=request.id, issued_on=NOW.date(), total=1000, reason="prix faux",
                client_name="Alpha Test", client_code="CU2612-0001", agency_block={},
                issued_by_user_id=office.manager.id,
            ),
        ]
    )  # fmt: skip
    office.db.commit()
    for statement in (
        "UPDATE client_invoices SET total = 5",
        "DELETE FROM client_invoices",
        "UPDATE client_invoice_lines SET amount = 5",
        "DELETE FROM client_invoice_lines",
        "UPDATE client_credit_note_requests SET reason = 'autre motif'",
        "DELETE FROM client_credit_note_decisions",
        "UPDATE client_credit_note_decisions SET decision = 'reject'",
        "UPDATE client_credit_notes SET total = 1",
        "DELETE FROM client_credit_notes",
    ):
        _refused(office, statement)
    for bad in (
        {"request_id": request.id},  # decided once
        {"decision": "confirm"},
        {"decision": "reject"},  # a rejection says why
        {"decision": "reject", "note": "  non "},
    ):
        office.db.add(
            ClientCreditNoteDecision(
                agency_id=office.agency_id, request_id=bad.pop("request_id", request.id),
                decision=bad.pop("decision", "approve"), decided_by_user_id=office.manager.id,
                **bad,
            )
        )  # fmt: skip
        with pytest.raises(IntegrityError):
            office.db.commit()
        office.db.rollback()
        rebind_tenant(office.db, office.agency_id)
    office.db.add(  # one credit note per invoice
        ClientCreditNote(
            agency_id=office.agency_id, seq=2, number="AV2612-0002", invoice_id=invoice.id,
            request_id=request.id, issued_on=NOW.date(), total=1000, reason="prix faux",
            client_name="Alpha Test", client_code="CU2612-0001", agency_block={},
            issued_by_user_id=office.manager.id,
        )
    )  # fmt: skip
    with pytest.raises(IntegrityError):
        office.db.commit()
    office.db.rollback()


def test_a_sale_is_held_by_one_live_invoice_and_released_only_once(office: Office) -> None:
    sale, client = _linked(office)
    first, second = _invoice(office, client), _invoice(office, client, 2, number="FA2612-0002")
    office.db.add_all([first, second])
    office.db.commit()
    office.db.add(ClientInvoiceSale(agency_id=office.agency_id, invoice_id=first.id, sale_id=sale))
    office.db.commit()
    office.db.add(ClientInvoiceSale(agency_id=office.agency_id, invoice_id=second.id, sale_id=sale))
    with pytest.raises(IntegrityError):  # on at most one live invoice
        office.db.commit()
    office.db.rollback()
    rebind_tenant(office.db, office.agency_id)
    for statement in (
        "UPDATE client_invoice_sales SET sale_id = sale_id + 1",
        "UPDATE client_invoice_sales SET released_at = CURRENT_TIMESTAMP",  # by nobody
        "UPDATE client_invoice_sales SET released_at = CURRENT_TIMESTAMP, released_by_user_id "
        "= (SELECT created_by_user_id FROM client_invoices LIMIT 1), released_reason = 'weird'",
        "DELETE FROM client_invoice_sales",
    ):
        _refused(office, statement)
    release = text(
        "UPDATE client_invoice_sales SET released_at = CURRENT_TIMESTAMP, "
        "released_by_user_id = :by, released_reason = 'credit_note'"
    )
    office.db.execute(release, {"by": office.manager.id})
    office.db.commit()
    with pytest.raises(IntegrityError):  # released once, for good
        office.db.execute(
            text(
                "UPDATE client_invoice_sales SET released_at = NULL, released_by_user_id = NULL, "
                "released_reason = NULL"
            )
        )
    office.db.rollback()
    rebind_tenant(office.db, office.agency_id)
    office.db.add(ClientInvoiceSale(agency_id=office.agency_id, invoice_id=second.id, sale_id=sale))
    office.db.commit()  # released: it may go on another invoice
    assert len(office.db.scalars(select(ClientInvoiceSale.id)).all()) == 2

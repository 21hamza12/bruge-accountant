"""client invoices: the invoices, their lines, the sales they hold, credit notes (phase G, G3)

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-18 18:00:00.000000

EXPAND-ONLY: six new tables, nothing existing is touched, so the previous release keeps working
on this database (it never reads them).

* ``client_invoices``: append-only. An invoice as issued: ``seq`` one running number per agency
  and ``number`` (``FA<yymm>-<sequence>``) made from it, both unique per agency; the client's
  name, phone and code and the agency's details (``agency_block``) as printed; the total, what
  was paid and what remained at issue (paid + remaining = total), the due date.
* ``client_invoice_lines``: append-only; one line per ticket as printed, the sale's version
  invoiced, the price on the sale's first ticket (decision 21). Its foreign key names the sale's
  link (``sale_clients``), not the sale.
* ``client_invoice_sales``: a sale an invoice holds. Never deleted, never edited, only released
  once (``released_at``, by whom, why: a trigger); a partial unique index keeps a sale on at
  most one live invoice.
* ``client_credit_note_requests``: append-only; « Annuler par un avoir », with a reason;
  ``needs_approval`` when the accountant entered it.
* ``client_credit_note_decisions``: append-only; the manager's one decision on a request (a
  rejection has a note).
* ``client_credit_notes``: append-only; the credit note (``AV<yymm>-<sequence>``, its own
  sequence) issued once a request counts, one per invoice and per request, with its own copy of
  the client's and the agency's details.

No row of these tables is ever deleted, and the append-only ones are never updated: triggers on
both databases (plpgsql functions pin their ``search_path``), on top of the missing UPDATE and
DELETE policies and grants. ``lock_timeout`` is 5 s.

Postgres: ENABLE and FORCE ROW LEVEL SECURITY; ``tenant_read`` and ``tenant_insert`` on each
table, ``tenant_update`` on ``client_invoice_sales`` only (to release one). When APP_DB_ROLE
names an existing role, the privileges of ``db_roles.GRANTS`` on these tables only are granted.

THE DOWNGRADE IRREVERSIBLY DESTROYS every invoice and credit note issued; take a backup first.
Sales, clients and payments are not touched.
"""

import logging
import os
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app import db_roles
from app.db_roles import ROLE_ENV_VAR

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

log = logging.getLogger("alembic.runtime.migration")

BIGINT_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
NOW = sa.func.now()
TENANT_ID = "app_current_agency_id()"
INVOICES = "client_invoices"
LINES = "client_invoice_lines"
HOLDS = "client_invoice_sales"
REQUESTS = "client_credit_note_requests"
DECISIONS = "client_credit_note_decisions"
NOTES = "client_credit_notes"
TABLES = (INVOICES, LINES, HOLDS, REQUESTS, DECISIONS, NOTES)
APPEND_ONLY = (INVOICES, LINES, REQUESTS, DECISIONS, NOTES)
UPDATABLE = (HOLDS,)
# Frozen copies of app.models (tests/test_migration_0023.py compares them).
INVOICE_PREFIX = "FA"
CREDIT_NOTE_PREFIX = "AV"
RELEASE_REASONS = "'credit_note'"
DECISION_VALUES = "'approve', 'reject'"
MIN_REASON = 5
DATE_FLOOR = "2020-01-01"
MAX_NAME = 120
INDEXES = {
    "ix_client_invoices_agency_client": (INVOICES, ["agency_id", "client_id"]),
    "ix_client_credit_note_requests_agency_invoice": (REQUESTS, ["agency_id", "invoice_id"]),
}
KEYED = {
    "ix_client_invoices_request_key": INVOICES,
    "ix_client_credit_note_requests_request_key": REQUESTS,
}
LIVE_SALE_INDEX = "ix_client_invoice_sales_live_sale"
HOLD_FIXED = ("id", "agency_id", "invoice_id", "sale_id", "created_at")
HOLD_MESSAGE = "a sale held by an invoice is only ever released, once"
_RELEASED_AGAIN = "OLD.released_at IS NOT NULL"
_SQLITE_HOLD_CHANGED = " OR ".join(
    [f"NEW.{c} IS NOT OLD.{c}" for c in HOLD_FIXED] + [_RELEASED_AGAIN]
)
_PG_HOLD_CHANGED = " OR ".join(
    [f"NEW.{c} IS DISTINCT FROM OLD.{c}" for c in HOLD_FIXED] + [_RELEASED_AGAIN]
)
SQLITE_TRIGGERS = (
    {
        f"trg_{table}_no_delete": (
            f"BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT, '{table} is never deleted'); END"
        )
        for table in TABLES
    }
    | {
        f"trg_{table}_no_update": (
            f"BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END"
        )
        for table in APPEND_ONLY
    }
    | {
        "trg_client_invoice_sales_fixed": (
            f"BEFORE UPDATE ON {HOLDS} WHEN {_SQLITE_HOLD_CHANGED} BEGIN "
            f"SELECT RAISE(ABORT, '{HOLD_MESSAGE}'); END"
        ),
    }
)
PG_SEARCH_PATH = "SET search_path = pg_catalog, public, pg_temp"
PG_FUNCTIONS = {
    "client_invoices_append_only()": f"""
CREATE FUNCTION client_invoices_append_only() RETURNS trigger LANGUAGE plpgsql
{PG_SEARCH_PATH} AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'check_violation';
END $$""",
    "client_invoice_sales_only_release()": f"""
CREATE FUNCTION client_invoice_sales_only_release() RETURNS trigger LANGUAGE plpgsql
{PG_SEARCH_PATH} AS $$
BEGIN
    IF {_PG_HOLD_CHANGED} THEN
        RAISE EXCEPTION '{HOLD_MESSAGE}' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$""",
}
PG_TRIGGERS = {
    **{
        f"trg_{table}_append_only": (
            table,
            "BEFORE UPDATE OR DELETE",
            "client_invoices_append_only()",
        )
        for table in APPEND_ONLY
    },
    "trg_client_invoice_sales_no_delete": (HOLDS, "BEFORE DELETE", "client_invoices_append_only()"),
    "trg_client_invoice_sales_fixed": (
        HOLDS,
        "BEFORE UPDATE",
        "client_invoice_sales_only_release()",
    ),
}


def _check(table: str, name: str, sqltext: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(sqltext, name=op.f(f"ck_{table}_{name}"))


def _agency_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["agency_id"],
        ["agencies.id"],
        name=op.f(f"fk_{table}_agency_id_agencies"),
        ondelete="RESTRICT",
    )


def _fk(name: str, column: str, target: str, target_column: str = "id") -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["agency_id", column],
        [f"{target}.agency_id", f"{target}.{target_column}"],
        name=op.f(name),
        ondelete="RESTRICT",
    )


def _stamp(name: str) -> sa.Column[datetime]:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=NOW, nullable=False)


def _money(name: str) -> sa.Column[Decimal]:
    return sa.Column(name, sa.Numeric(14, 2), nullable=False)


def _number(t: str, prefix: str) -> sa.CheckConstraint:
    return _check(
        t,
        "number_format",
        f"substr(number, 1, 2) = '{prefix}' AND length(number) BETWEEN 11 AND 24",
    )


def _client_copy(t: str) -> list[Any]:
    return [
        sa.Column("client_name", sa.String(length=MAX_NAME), nullable=False),
        sa.Column("client_phone", sa.String(length=20), nullable=True),
        sa.Column("client_code", sa.String(length=24), nullable=False),
        sa.Column("agency_block", JSON_TYPE, nullable=False),
        _check(t, "client_name_length", f"length(trim(client_name)) BETWEEN 1 AND {MAX_NAME}"),
    ]


def _key_check(t: str) -> sa.CheckConstraint:
    return _check(
        t, "request_key_length", "request_key IS NULL OR length(request_key) BETWEEN 1 AND 64"
    )


def _create_invoices() -> None:
    t = INVOICES
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("number", sa.String(length=24), nullable=False),
        sa.Column("client_id", BIGINT_ID, nullable=False),
        sa.Column("issued_on", sa.Date(), nullable=False),
        sa.Column("due_on", sa.Date(), nullable=False),
        _money("total"),
        _money("paid"),
        _money("remaining"),
        *_client_copy(t),
        sa.Column("created_by_user_id", BIGINT_ID, nullable=False),
        sa.Column("request_key", sa.String(length=64), nullable=True),
        _stamp("created_at"),
        _check(t, "seq_positive", "seq >= 1"),
        _number(t, INVOICE_PREFIX),
        _check(t, "total_positive", "total > 0"),
        _check(t, "paid_and_remaining", "paid >= 0 AND remaining > 0"),
        _check(t, "adds_up", "paid + remaining = total"),
        _check(t, "due_after_issue", "due_on > issued_on"),
        _check(t, "issued_on_floor", f"issued_on >= '{DATE_FLOOR}'"),
        _key_check(t),
        _agency_fk(t),
        _fk("fk_client_invoices_agency_client", "client_id", "clients"),
        _fk("fk_client_invoices_agency_created_by", "created_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_invoices")),
        sa.UniqueConstraint("agency_id", "id", name=op.f("uq_client_invoices_agency_id_id")),
        sa.UniqueConstraint("agency_id", "seq", name=op.f("uq_client_invoices_agency_seq")),
        sa.UniqueConstraint("agency_id", "number", name=op.f("uq_client_invoices_agency_number")),
    )


def _create_lines() -> None:
    t = LINES
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("invoice_id", BIGINT_ID, nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("sale_id", BIGINT_ID, nullable=False),
        sa.Column("sale_version", sa.Integer(), nullable=False),
        sa.Column("sale_day", sa.Date(), nullable=False),
        sa.Column("first_of_sale", sa.Boolean(), nullable=False),
        sa.Column("doc_number", sa.String(length=15), nullable=True),
        sa.Column("pax_name", sa.String(length=120), nullable=True),
        sa.Column("rloc", sa.String(length=16), nullable=True),
        _money("amount"),
        _money("paid"),
        _money("remaining"),
        _check(t, "position_positive", "position >= 1"),
        _check(t, "sale_version_positive", "sale_version >= 1"),
        _check(t, "not_negative", "amount >= 0 AND paid >= 0 AND remaining >= 0"),
        _check(t, "adds_up", "paid + remaining = amount"),
        _check(t, "price_on_first_ticket", "first_of_sale OR amount = 0"),
        _agency_fk(t),
        _fk("fk_client_invoice_lines_agency_invoice", "invoice_id", INVOICES),
        _fk("fk_client_invoice_lines_agency_sale", "sale_id", "sale_clients", "sale_id"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_invoice_lines")),
        sa.UniqueConstraint(
            "agency_id", "invoice_id", "position", name=op.f("uq_client_invoice_lines_position")
        ),
    )


def _create_holds() -> None:
    t = HOLDS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("invoice_id", BIGINT_ID, nullable=False),
        sa.Column("sale_id", BIGINT_ID, nullable=False),
        _stamp("created_at"),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_by_user_id", BIGINT_ID, nullable=True),
        sa.Column("released_reason", sa.String(length=20), nullable=True),
        _check(t, "released_by_whom", "(released_at IS NULL) = (released_by_user_id IS NULL)"),
        _check(t, "released_why", "(released_at IS NULL) = (released_reason IS NULL)"),
        _check(
            t,
            "released_reason",
            f"released_reason IS NULL OR released_reason IN ({RELEASE_REASONS})",
        ),
        _agency_fk(t),
        _fk("fk_client_invoice_sales_agency_invoice", "invoice_id", INVOICES),
        _fk("fk_client_invoice_sales_agency_sale", "sale_id", "sale_clients", "sale_id"),
        _fk("fk_client_invoice_sales_agency_released_by", "released_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_invoice_sales")),
        sa.UniqueConstraint(
            "agency_id", "invoice_id", "sale_id", name=op.f("uq_client_invoice_sales_invoice_sale")
        ),
    )


def _create_requests() -> None:
    t = REQUESTS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("invoice_id", BIGINT_ID, nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("needs_approval", sa.Boolean(), nullable=False),
        sa.Column("created_by_user_id", BIGINT_ID, nullable=False),
        sa.Column("request_key", sa.String(length=64), nullable=True),
        _stamp("created_at"),
        _check(t, "reason_length", f"length(trim(reason)) >= {MIN_REASON}"),
        _key_check(t),
        _agency_fk(t),
        _fk("fk_client_credit_note_requests_agency_invoice", "invoice_id", INVOICES),
        _fk("fk_client_credit_note_requests_agency_created_by", "created_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_credit_note_requests")),
        sa.UniqueConstraint(
            "agency_id", "id", name=op.f("uq_client_credit_note_requests_agency_id_id")
        ),
    )


def _create_decisions() -> None:
    t = DECISIONS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("request_id", BIGINT_ID, nullable=False),
        sa.Column("decision", sa.String(length=8), nullable=False),
        sa.Column("decided_by_user_id", BIGINT_ID, nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        _stamp("created_at"),
        _check(t, "decision", f"decision IN ({DECISION_VALUES})"),
        _check(t, "note_length", f"note IS NULL OR length(trim(note)) >= {MIN_REASON}"),
        _check(t, "reject_has_note", "decision <> 'reject' OR note IS NOT NULL"),
        _agency_fk(t),
        _fk("fk_client_credit_note_decisions_agency_request", "request_id", REQUESTS),
        _fk("fk_client_credit_note_decisions_agency_decided_by", "decided_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_credit_note_decisions")),
        sa.UniqueConstraint(
            "agency_id", "request_id", name=op.f("uq_client_credit_note_decisions_request")
        ),
    )


def _create_notes() -> None:
    t = NOTES
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("number", sa.String(length=24), nullable=False),
        sa.Column("invoice_id", BIGINT_ID, nullable=False),
        sa.Column("request_id", BIGINT_ID, nullable=False),
        sa.Column("issued_on", sa.Date(), nullable=False),
        _money("total"),
        sa.Column("reason", sa.Text(), nullable=False),
        *_client_copy(t),
        sa.Column("issued_by_user_id", BIGINT_ID, nullable=False),
        _stamp("created_at"),
        _check(t, "seq_positive", "seq >= 1"),
        _number(t, CREDIT_NOTE_PREFIX),
        _check(t, "total_positive", "total > 0"),
        _check(t, "issued_on_floor", f"issued_on >= '{DATE_FLOOR}'"),
        _check(t, "reason_length", f"length(trim(reason)) >= {MIN_REASON}"),
        _agency_fk(t),
        _fk("fk_client_credit_notes_agency_invoice", "invoice_id", INVOICES),
        _fk("fk_client_credit_notes_agency_request", "request_id", REQUESTS),
        _fk("fk_client_credit_notes_agency_issued_by", "issued_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_credit_notes")),
        sa.UniqueConstraint("agency_id", "seq", name=op.f("uq_client_credit_notes_agency_seq")),
        sa.UniqueConstraint(
            "agency_id", "number", name=op.f("uq_client_credit_notes_agency_number")
        ),
        sa.UniqueConstraint("agency_id", "invoice_id", name=op.f("uq_client_credit_notes_invoice")),
        sa.UniqueConstraint("agency_id", "request_id", name=op.f("uq_client_credit_notes_request")),
    )


def _create_tables() -> None:
    _create_invoices()
    _create_lines()
    _create_holds()
    _create_requests()
    _create_decisions()
    _create_notes()
    for name, (table, columns) in INDEXES.items():
        op.create_index(name, table, columns)
    keyed = sa.column("request_key").is_not(None)
    for name, table in KEYED.items():
        op.create_index(
            name,
            table,
            ["agency_id", "request_key"],
            unique=True,
            sqlite_where=keyed,
            postgresql_where=keyed,
        )
    live = sa.column("released_at").is_(None)
    op.create_index(
        LIVE_SALE_INDEX,
        HOLDS,
        ["agency_id", "sale_id"],
        unique=True,
        sqlite_where=live,
        postgresql_where=live,
    )


def _postgres_rules() -> None:
    for definition in PG_FUNCTIONS.values():
        op.execute(definition)
    for name, (table, when, function) in PG_TRIGGERS.items():
        op.execute(
            f"CREATE TRIGGER {name} {when} ON {table} FOR EACH ROW EXECUTE FUNCTION {function}"
        )
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_read ON {table} FOR SELECT USING (agency_id = {TENANT_ID})"
        )
        op.execute(
            f"CREATE POLICY tenant_insert ON {table} FOR INSERT "
            f"WITH CHECK (agency_id = {TENANT_ID})"
        )
    for table in UPDATABLE:
        op.execute(
            f"CREATE POLICY tenant_update ON {table} FOR UPDATE "
            f"USING (agency_id = {TENANT_ID}) WITH CHECK (agency_id = {TENANT_ID})"
        )


def upgrade() -> None:
    bind = op.get_bind()
    role = None
    if bind.dialect.name == "postgresql":
        role = db_roles.configured_role(
            bind, os.environ.get(ROLE_ENV_VAR, ""), must_exist=True
        )  # fail before any DDL on a bad name
        op.execute("SET LOCAL lock_timeout = '5s'")  # never queue behind a long transaction
    _create_tables()
    if bind.dialect.name != "postgresql":
        for name, body in SQLITE_TRIGGERS.items():
            op.execute(f"CREATE TRIGGER {name} {body}")
        return
    _postgres_rules()
    if role is None:
        log.warning(
            "%s is not set: single-role mode. No privileges were granted on %s.",
            ROLE_ENV_VAR,
            ", ".join(TABLES),
        )
        return
    db_roles.apply_grants(bind, role, tables=TABLES)


def downgrade() -> None:
    bind = op.get_bind()
    postgres = bind.dialect.name == "postgresql"
    if postgres:
        role = db_roles.configured_role(bind, os.environ.get(ROLE_ENV_VAR, ""), must_exist=False)
        if role is not None:
            db_roles.revoke_table_grants(bind, role, TABLES)
    else:
        for name in SQLITE_TRIGGERS:
            op.execute(f"DROP TRIGGER {name}")
    # Policies, indexes and the Postgres triggers go with their tables.
    for table in reversed(TABLES):
        op.drop_table(table)
    if postgres:
        for signature in reversed(PG_FUNCTIONS):
            op.execute(f"DROP FUNCTION {signature}")

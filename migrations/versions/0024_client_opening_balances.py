"""client opening balances: one total per client owed before the application (phase G, G6)

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-18 22:00:00.000000

EXPAND-ONLY: three new tables, nothing existing is touched, so the previous release keeps
working on this database (it never reads them).

* ``client_opening_balances``: append-only. What a client still owed before the application
  started (decision 32): an amount (> 0), the day it stood (``as_of``, never before the floor
  the statements use), an optional note, who typed it, ``needs_approval`` when the accountant
  did. No invoice number, no ticket.
* ``client_opening_balance_decisions``: append-only; the manager's one decision on an opening
  balance the accountant entered (a refusal has a note of 5 characters at least; an
  approval's may be short).
* ``client_opening_balance_cancellations``: append-only; the manager cancels an opening balance
  that counts, with a reason, once (a reversal: the amount is never updated).

At most one live opening balance per client (pending or counted) is the service's rule, checked
under the clients' advisory lock: whether one is live is in the other two tables, so no partial
unique index can say it. Indexes: the client of an opening balance (what an account reads), the
request key of its author (a double click), one decision and one cancellation per opening balance (unique).

No row of these tables is ever updated or deleted: triggers on both databases (the plpgsql
function pins its ``search_path``), on top of the missing UPDATE and DELETE policies and grants.
``lock_timeout`` is 5 s.

Postgres: ENABLE and FORCE ROW LEVEL SECURITY; ``tenant_read`` and ``tenant_insert`` on each
table, no UPDATE or DELETE policy. When APP_DB_ROLE names an existing role, the privileges of
``db_roles.GRANTS`` on these tables only are granted.

THE DOWNGRADE IRREVERSIBLY DESTROYS every opening balance entered; take a backup first. Sales,
clients, payments and invoices are not touched.
"""

import logging
import os
from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa
from alembic import op

from app import db_roles
from app.db_roles import ROLE_ENV_VAR

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

log = logging.getLogger("alembic.runtime.migration")

BIGINT_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
NOW = sa.func.now()
TENANT_ID = "app_current_agency_id()"
OPENINGS = "client_opening_balances"
DECISIONS = "client_opening_balance_decisions"
CANCELLATIONS = "client_opening_balance_cancellations"
TABLES = (OPENINGS, DECISIONS, CANCELLATIONS)
# Frozen copies of app.models (tests/test_migration_0024.py compares them).
DECISION_VALUES = "'approve', 'reject'"
MIN_REASON = 5
DATE_FLOOR = "2020-01-01"
MAX_NOTE = 200
CLIENT_INDEX = "ix_client_opening_balances_agency_client"
KEY_INDEX = "ix_client_opening_balances_request_key"
SQLITE_TRIGGERS = {
    f"trg_{table}_no_delete": (
        f"BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT, '{table} is never deleted'); END"
    )
    for table in TABLES
} | {
    f"trg_{table}_no_update": (
        f"BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END"
    )
    for table in TABLES
}
PG_SEARCH_PATH = "SET search_path = pg_catalog, public, pg_temp"
PG_FUNCTION = "client_opening_balances_append_only()"
PG_FUNCTION_SQL = f"""
CREATE FUNCTION {PG_FUNCTION} RETURNS trigger LANGUAGE plpgsql
{PG_SEARCH_PATH} AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'check_violation';
END $$"""
PG_TRIGGERS = {f"trg_{table}_append_only": table for table in TABLES}


def _check(table: str, name: str, sqltext: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(sqltext, name=op.f(f"ck_{table}_{name}"))


def _agency_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["agency_id"],
        ["agencies.id"],
        name=op.f(f"fk_{table}_agency_id_agencies"),
        ondelete="RESTRICT",
    )


def _fk(name: str, column: str, target: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["agency_id", column],
        [f"{target}.agency_id", f"{target}.id"],
        name=op.f(name),
        ondelete="RESTRICT",
    )


def _stamp(name: str) -> sa.Column[datetime]:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=NOW, nullable=False)


def _create_openings() -> None:
    t = OPENINGS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("client_id", BIGINT_ID, nullable=False),
        sa.Column("as_of", sa.Date(), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("needs_approval", sa.Boolean(), nullable=False),
        sa.Column("created_by_user_id", BIGINT_ID, nullable=False),
        sa.Column("request_key", sa.String(length=64), nullable=True),
        _stamp("created_at"),
        _check(t, "amount_positive", "amount > 0"),
        _check(t, "as_of_floor", f"as_of >= '{DATE_FLOOR}'"),
        _check(t, "note_length", f"note IS NULL OR length(trim(note)) BETWEEN 1 AND {MAX_NOTE}"),
        _check(
            t, "request_key_length", "request_key IS NULL OR length(request_key) BETWEEN 1 AND 64"
        ),
        _agency_fk(t),
        _fk("fk_client_opening_balances_agency_client", "client_id", "clients"),
        _fk("fk_client_opening_balances_agency_created_by", "created_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_opening_balances")),
        sa.UniqueConstraint(
            "agency_id", "id", name=op.f("uq_client_opening_balances_agency_id_id")
        ),
    )


def _create_decisions() -> None:
    t = DECISIONS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("opening_id", BIGINT_ID, nullable=False),
        sa.Column("decision", sa.String(length=8), nullable=False),
        sa.Column("decided_by_user_id", BIGINT_ID, nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        _stamp("created_at"),
        _check(t, "decision", f"decision IN ({DECISION_VALUES})"),
        # an approval's note may be short; a refusal says why in MIN_REASON characters at least
        _check(t, "note_length", "note IS NULL OR length(trim(note)) >= 1"),
        _check(
            t,
            "reject_has_note",
            f"decision <> 'reject' OR (note IS NOT NULL AND length(trim(note)) >= {MIN_REASON})",
        ),
        _agency_fk(t),
        _fk("fk_client_opening_balance_decisions_agency_opening", "opening_id", OPENINGS),
        _fk("fk_client_opening_balance_decisions_agency_decided_by", "decided_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_opening_balance_decisions")),
        sa.UniqueConstraint(
            "agency_id", "opening_id", name=op.f("uq_client_opening_balance_decisions_opening")
        ),
    )


def _create_cancellations() -> None:
    t = CANCELLATIONS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("opening_id", BIGINT_ID, nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("cancelled_by_user_id", BIGINT_ID, nullable=False),
        _stamp("created_at"),
        _check(t, "reason_length", f"length(trim(reason)) >= {MIN_REASON}"),
        _agency_fk(t),
        _fk("fk_client_opening_balance_cancellations_agency_opening", "opening_id", OPENINGS),
        _fk(
            "fk_client_opening_balance_cancellations_agency_cancelled_by",
            "cancelled_by_user_id",
            "users",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_opening_balance_cancellations")),
        sa.UniqueConstraint(
            "agency_id",
            "opening_id",
            name=op.f("uq_client_opening_balance_cancellations_opening"),
        ),
    )


def _create_tables() -> None:
    _create_openings()
    _create_decisions()
    _create_cancellations()
    op.create_index(CLIENT_INDEX, OPENINGS, ["agency_id", "client_id"])
    keyed = sa.column("request_key").is_not(None)
    op.create_index(
        KEY_INDEX,
        OPENINGS,
        ["agency_id", "created_by_user_id", "request_key"],
        unique=True,
        sqlite_where=keyed,
        postgresql_where=keyed,
    )


def _postgres_rules() -> None:
    op.execute(PG_FUNCTION_SQL)
    for name, table in PG_TRIGGERS.items():
        op.execute(
            f"CREATE TRIGGER {name} BEFORE UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {PG_FUNCTION}"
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
        op.execute(f"DROP FUNCTION {PG_FUNCTION}")

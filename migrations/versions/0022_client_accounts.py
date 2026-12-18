"""client accounts: payments, the sales they were put on, refunds, cancellations (phase G, G2)

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-18 12:00:00.000000

EXPAND-ONLY: six new tables, nothing existing is touched, so the previous release keeps working
on this database (it never reads them).

* ``client_payments``: append-only. ``seq`` is one running number per agency and ``number``
  (``RG<yymm>-<sequence>``) is made from it; both unique per agency. Amount > 0, a method of the
  sales' list except ``credit``, an optional reference, who received it and who recorded it.
* ``client_payment_choices``: a sale ticked on a payment. Never deleted, never edited, only
  withdrawn once (``withdrawn_at``, by whom, why: a trigger). Its foreign key names the sale's
  link (``sale_clients``), not the sale: a payment never locks a sale an agent is saving.
* ``client_refunds``: append-only; money given back, with a reason; ``needs_approval`` when the
  accountant entered it.
* ``client_payment_cancellations``: append-only; a payment recorded by mistake, with a reason.
* ``client_account_decisions``: append-only; the manager's one decision on a refund or a
  cancellation (exactly one of the two, unique per item).
* ``client_counter_answers``: append-only; a person's answer on a sale whose counter history
  contradicts itself (« the cash was received » or « it is owed »), with the figures it was
  given on. The last one on a sale replaces the earlier ones. Not a payment: no number.

``confirmed_moved`` (on a refund, and on the decision that approves one): the manager confirmed
giving back a credit that came from a paid credit sale that moved, so it stops asking again.

No row of these tables is ever deleted, and the append-only ones are never updated: triggers on
both databases (plpgsql functions pin their ``search_path``), on top of the missing UPDATE and
DELETE policies and grants. ``lock_timeout`` is 5 s.

Postgres: ENABLE and FORCE ROW LEVEL SECURITY; ``tenant_read`` and ``tenant_insert`` on each
table, ``tenant_update`` on ``client_payment_choices`` only (to withdraw one). When APP_DB_ROLE
names an existing role, the privileges of ``db_roles.GRANTS`` on these tables only are granted.

THE DOWNGRADE IRREVERSIBLY DESTROYS every payment, refund, cancellation and answer recorded;
take a backup first. Sales and clients are not touched.
"""

import logging
import os
from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa
from alembic import op

from app import db_roles
from app.db_roles import ROLE_ENV_VAR

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

log = logging.getLogger("alembic.runtime.migration")

BIGINT_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
NOW = sa.func.now()
TENANT_ID = "app_current_agency_id()"
PAYMENTS = "client_payments"
CHOICES = "client_payment_choices"
REFUNDS = "client_refunds"
CANCELLATIONS = "client_payment_cancellations"
DECISIONS = "client_account_decisions"
ANSWERS = "client_counter_answers"
TABLES = (PAYMENTS, CHOICES, REFUNDS, CANCELLATIONS, DECISIONS, ANSWERS)
APPEND_ONLY = (PAYMENTS, REFUNDS, CANCELLATIONS, DECISIONS, ANSWERS)
UPDATABLE = (CHOICES,)
# Frozen copies of app.models (tests/test_migration_0022.py compares them).
METHODS = "'cash', 'bankily', 'masrvi', 'sedad', 'virement', 'cheque'"
CHOICE_REASONS = "'undone', 'payment_cancelled'"
DECISION_VALUES = "'approve', 'reject'"
DOUBT_VALUES = "'credit', 'raised'"
ANSWER_VALUES = "'received', 'owed'"
MIN_REASON = 5
DATE_FLOOR = "2020-01-01"
INDEXES = {
    "ix_client_payments_agency_client_paid_on": (PAYMENTS, ["agency_id", "client_id", "paid_on"]),
    "ix_client_payment_choices_agency_sale": (CHOICES, ["agency_id", "sale_id"]),
    "ix_client_refunds_agency_client": (REFUNDS, ["agency_id", "client_id"]),
    "ix_client_refunds_agency_sale": (REFUNDS, ["agency_id", "sale_id"]),
    "ix_client_payment_cancellations_agency_payment": (CANCELLATIONS, ["agency_id", "payment_id"]),
    "ix_client_counter_answers_agency_sale": (ANSWERS, ["agency_id", "sale_id"]),
}
KEYED = {
    "ix_client_payments_request_key": PAYMENTS,
    "ix_client_refunds_request_key": REFUNDS,
    "ix_client_payment_cancellations_request_key": CANCELLATIONS,
    "ix_client_counter_answers_request_key": ANSWERS,
}
CHOICE_FIXED = ("id", "agency_id", "payment_id", "sale_id", "created_at")
CHOICE_MESSAGE = "a ticked sale is only ever withdrawn, once"
_WITHDRAWN_AGAIN = "OLD.withdrawn_at IS NOT NULL"
_SQLITE_CHOICE_CHANGED = " OR ".join(
    [f"NEW.{c} IS NOT OLD.{c}" for c in CHOICE_FIXED] + [_WITHDRAWN_AGAIN]
)
_PG_CHOICE_CHANGED = " OR ".join(
    [f"NEW.{c} IS DISTINCT FROM OLD.{c}" for c in CHOICE_FIXED] + [_WITHDRAWN_AGAIN]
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
        "trg_client_payment_choices_fixed": (
            f"BEFORE UPDATE ON {CHOICES} WHEN {_SQLITE_CHOICE_CHANGED} BEGIN "
            f"SELECT RAISE(ABORT, '{CHOICE_MESSAGE}'); END"
        ),
    }
)
PG_SEARCH_PATH = "SET search_path = pg_catalog, public, pg_temp"
PG_FUNCTIONS = {
    "client_accounts_append_only()": f"""
CREATE FUNCTION client_accounts_append_only() RETURNS trigger LANGUAGE plpgsql
{PG_SEARCH_PATH} AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'check_violation';
END $$""",
    "client_payment_choices_only_withdraw()": f"""
CREATE FUNCTION client_payment_choices_only_withdraw() RETURNS trigger LANGUAGE plpgsql
{PG_SEARCH_PATH} AS $$
BEGIN
    IF {_PG_CHOICE_CHANGED} THEN
        RAISE EXCEPTION '{CHOICE_MESSAGE}' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$""",
}
PG_TRIGGERS = {
    **{
        f"trg_{table}_append_only": (
            table,
            "BEFORE UPDATE OR DELETE",
            "client_accounts_append_only()",
        )
        for table in APPEND_ONLY
    },
    "trg_client_payment_choices_no_delete": (
        CHOICES,
        "BEFORE DELETE",
        "client_accounts_append_only()",
    ),
    "trg_client_payment_choices_fixed": (
        CHOICES,
        "BEFORE UPDATE",
        "client_payment_choices_only_withdraw()",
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


def _money_checks(t: str, day: str) -> list[sa.CheckConstraint]:
    return [
        _check(t, "amount_positive", "amount > 0"),
        _check(t, "method", f"method IN ({METHODS})"),
        _check(
            t,
            "reference_length",
            "reference IS NULL OR length(trim(reference)) BETWEEN 1 AND 64",
        ),
        _check(t, f"{day}_floor", f"{day} >= '{DATE_FLOOR}'"),
    ]


def _key_check(t: str) -> sa.CheckConstraint:
    return _check(
        t, "request_key_length", "request_key IS NULL OR length(request_key) BETWEEN 1 AND 64"
    )


def _create_payments() -> None:
    t = PAYMENTS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("number", sa.String(length=24), nullable=False),
        sa.Column("client_id", BIGINT_ID, nullable=False),
        sa.Column("paid_on", sa.Date(), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("method", sa.String(length=16), nullable=False),
        sa.Column("reference", sa.String(length=64), nullable=True),
        sa.Column("received_by_user_id", BIGINT_ID, nullable=False),
        sa.Column("recorded_by_user_id", BIGINT_ID, nullable=False),
        sa.Column("request_key", sa.String(length=64), nullable=True),
        _stamp("created_at"),
        _check(t, "seq_positive", "seq >= 1"),
        _check(
            t, "number_format", "substr(number, 1, 2) = 'RG' AND length(number) BETWEEN 11 AND 24"
        ),
        *_money_checks(t, "paid_on"),
        _key_check(t),
        _agency_fk(t),
        _fk("fk_client_payments_agency_client", "client_id", "clients"),
        _fk("fk_client_payments_agency_received_by", "received_by_user_id", "users"),
        _fk("fk_client_payments_agency_recorded_by", "recorded_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_payments")),
        sa.UniqueConstraint("agency_id", "id", name=op.f("uq_client_payments_agency_id_id")),
        sa.UniqueConstraint("agency_id", "seq", name=op.f("uq_client_payments_agency_seq")),
        sa.UniqueConstraint("agency_id", "number", name=op.f("uq_client_payments_agency_number")),
    )


def _create_choices() -> None:
    t = CHOICES
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("payment_id", BIGINT_ID, nullable=False),
        sa.Column("sale_id", BIGINT_ID, nullable=False),
        _stamp("created_at"),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("withdrawn_by_user_id", BIGINT_ID, nullable=True),
        sa.Column("withdrawn_reason", sa.String(length=20), nullable=True),
        _check(t, "withdrawn_by_whom", "(withdrawn_at IS NULL) = (withdrawn_by_user_id IS NULL)"),
        _check(t, "withdrawn_why", "(withdrawn_at IS NULL) = (withdrawn_reason IS NULL)"),
        _check(
            t,
            "withdrawn_reason",
            f"withdrawn_reason IS NULL OR withdrawn_reason IN ({CHOICE_REASONS})",
        ),
        _agency_fk(t),
        _fk("fk_client_payment_choices_agency_payment", "payment_id", PAYMENTS),
        _fk("fk_client_payment_choices_agency_sale", "sale_id", "sale_clients", "sale_id"),
        _fk("fk_client_payment_choices_agency_withdrawn_by", "withdrawn_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_payment_choices")),
        sa.UniqueConstraint(
            "agency_id",
            "payment_id",
            "sale_id",
            name=op.f("uq_client_payment_choices_payment_sale"),
        ),
    )


def _create_refunds() -> None:
    t = REFUNDS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("client_id", BIGINT_ID, nullable=False),
        sa.Column("refunded_on", sa.Date(), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("method", sa.String(length=16), nullable=False),
        sa.Column("reference", sa.String(length=64), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("sale_id", BIGINT_ID, nullable=True),
        sa.Column("at_counter", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("needs_approval", sa.Boolean(), nullable=False),
        sa.Column("confirmed_moved", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_by_user_id", BIGINT_ID, nullable=False),
        sa.Column("request_key", sa.String(length=64), nullable=True),
        _stamp("created_at"),
        *_money_checks(t, "refunded_on"),
        _check(t, "reason_length", f"length(trim(reason)) >= {MIN_REASON}"),
        _check(t, "counter_names_a_sale", "NOT at_counter OR sale_id IS NOT NULL"),
        _key_check(t),
        _agency_fk(t),
        _fk("fk_client_refunds_agency_client", "client_id", "clients"),
        _fk("fk_client_refunds_agency_sale", "sale_id", "sale_clients", "sale_id"),
        _fk("fk_client_refunds_agency_created_by", "created_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_refunds")),
        sa.UniqueConstraint("agency_id", "id", name=op.f("uq_client_refunds_agency_id_id")),
    )


def _create_cancellations() -> None:
    t = CANCELLATIONS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("payment_id", BIGINT_ID, nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("needs_approval", sa.Boolean(), nullable=False),
        sa.Column("created_by_user_id", BIGINT_ID, nullable=False),
        sa.Column("request_key", sa.String(length=64), nullable=True),
        _stamp("created_at"),
        _check(t, "reason_length", f"length(trim(reason)) >= {MIN_REASON}"),
        _key_check(t),
        _agency_fk(t),
        _fk("fk_client_payment_cancellations_agency_payment", "payment_id", PAYMENTS),
        _fk("fk_client_payment_cancellations_agency_created_by", "created_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_payment_cancellations")),
        sa.UniqueConstraint(
            "agency_id", "id", name=op.f("uq_client_payment_cancellations_agency_id_id")
        ),
    )


def _create_decisions() -> None:
    t = DECISIONS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("refund_id", BIGINT_ID, nullable=True),
        sa.Column("cancellation_id", BIGINT_ID, nullable=True),
        sa.Column("decision", sa.String(length=8), nullable=False),
        sa.Column("decided_by_user_id", BIGINT_ID, nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("confirmed_moved", sa.Boolean(), server_default=sa.false(), nullable=False),
        _stamp("created_at"),
        _check(t, "one_item", "(refund_id IS NULL) <> (cancellation_id IS NULL)"),
        _check(t, "decision", f"decision IN ({DECISION_VALUES})"),
        _agency_fk(t),
        _fk("fk_client_account_decisions_agency_refund", "refund_id", REFUNDS),
        _fk("fk_client_account_decisions_agency_cancellation", "cancellation_id", CANCELLATIONS),
        _fk("fk_client_account_decisions_agency_decided_by", "decided_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_account_decisions")),
        sa.UniqueConstraint(
            "agency_id", "refund_id", name=op.f("uq_client_account_decisions_refund")
        ),
        sa.UniqueConstraint(
            "agency_id", "cancellation_id", name=op.f("uq_client_account_decisions_cancellation")
        ),
    )


def _create_answers() -> None:
    t = ANSWERS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("client_id", BIGINT_ID, nullable=False),
        sa.Column("sale_id", BIGINT_ID, nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("doubt", sa.String(length=8), nullable=False),
        sa.Column("answer", sa.String(length=8), nullable=False),
        sa.Column("received", sa.Numeric(14, 2), nullable=False),
        sa.Column("given_back", sa.Numeric(14, 2), nullable=False),
        sa.Column("pb", sa.Numeric(14, 2), nullable=False),
        sa.Column("answered_by_user_id", BIGINT_ID, nullable=False),
        sa.Column("request_key", sa.String(length=64), nullable=True),
        _stamp("created_at"),
        _check(t, "doubt", f"doubt IN ({DOUBT_VALUES})"),
        _check(t, "answer", f"answer IN ({ANSWER_VALUES})"),
        _check(t, "version_positive", "version_no >= 1"),
        _check(t, "amounts_not_negative", "received >= 0 AND given_back >= 0 AND pb >= 0"),
        _key_check(t),
        _agency_fk(t),
        _fk("fk_client_counter_answers_agency_client", "client_id", "clients"),
        _fk("fk_client_counter_answers_agency_sale", "sale_id", "sale_clients", "sale_id"),
        _fk("fk_client_counter_answers_agency_answered_by", "answered_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_counter_answers")),
    )


def _create_tables() -> None:
    _create_payments()
    _create_choices()
    _create_refunds()
    _create_cancellations()
    _create_decisions()
    _create_answers()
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

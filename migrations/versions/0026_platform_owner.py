"""platform owner: the owner's account, sessions, payments from agencies, agency suspension (I1)

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-19 10:00:00.000000

EXPAND-ONLY: one nullable column and four new tables, new policies and wider grants on
``agencies``. The previous release keeps working on this database (it never reads the new
tables, never updates an agency, and simply does not enforce a suspension). See
docs/design/20-owner-dashboard-plan.md.

* ``agencies.suspended_at``: NULL means active.
* ``platform_owners``: the platform owner (no agency). Created by the ``create-owner`` command
  with the owner connection; the application role may only read and update its own row.
* ``owner_sessions``: the owner's server-side sessions (sha256 of the token, CSRF secret).
* ``owner_payments``: append-only; a payment an agency made to the owner, recorded by hand
  (amount > 0, currency, date paid, method, optional period covered, optional note,
  ``request_key`` unique per owner against a double submit).
* ``owner_payment_cancellations``: append-only; once per payment, with a reason.

Postgres. ``app_current_owner_id()`` reads ``app.owner_id`` (NULL when unset or empty: fails
closed), set by ``app.tenancy.bind_owner`` only. On the four new tables: ENABLE and FORCE ROW
LEVEL SECURITY, and only owner policies (no agency policy at all: under a tenant binding they
show zero rows and refuse every write):

* ``platform_owners``: ``owner_login_lookup`` (SELECT, exact ``app.owner_login_phone``),
  ``owner_self`` (ALL, the bound owner's own row);
* ``owner_sessions``: ``owner_session_lookup`` (SELECT, exact ``app.owner_session_token_hash``),
  ``owner_self`` (ALL, the bound owner's own sessions);
* ``owner_payments`` and ``owner_payment_cancellations``: ``owner_read`` (SELECT, an owner is
  bound) and ``owner_insert`` (INSERT, written by the bound owner). No UPDATE or DELETE policy,
  and a trigger refuses both (the plpgsql function pins its ``search_path``).

On existing tables, SELECT-only reads for the owner binding: ``agencies.owner_read``,
``users.owner_read`` (the dashboard counts accounts per agency) and ``user_sessions.owner_read``
(the date of last activity per agency). ``agencies.owner_update`` lets the owner suspend; the
RESTRICTIVE ``agencies.owner_only_update`` makes every UPDATE of an agency need the owner
binding (an agency cannot un-suspend or rename itself, in both deployment modes). With a
separate app role, the RESTRICTIVE ``agencies.owner_only_insert`` (for that role only) makes its
INSERT of an agency need the owner binding too: the web adds agencies from the owner's page and
nowhere else, while the owner connection (``bootstrap-agency``, ``seed-demo``) keeps working as
before. No business
table (sales, tickets, clients, partners, invoices, chat, ...) gets any owner policy.

Grants (when APP_DB_ROLE names an existing role): ``db_roles.GRANTS`` on the new tables, and
``agencies`` goes from SELECT to SELECT, INSERT, UPDATE (the owner adds agencies from the web; an
INSERT still has to pass ``tenant_isolation``). SQLite: triggers refuse UPDATE and DELETE of the
two payment tables. ``lock_timeout`` is 5 s (the ALTER of ``agencies`` takes a brief lock).

THE DOWNGRADE IRREVERSIBLY DESTROYS the owner account, its sessions and every payment recorded,
and forgets which agencies were suspended (they become active again); take a backup first.
"""

import logging
import os
from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa
from alembic import op

from app import db_roles
from app.db_roles import ROLE_ENV_VAR

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

log = logging.getLogger("alembic.runtime.migration")

BIGINT_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
NOW = sa.func.now()
OWNER_ID = "app_current_owner_id()"
OWNER_BOUND = f"{OWNER_ID} IS NOT NULL"
OWNERS = "platform_owners"
SESSIONS = "owner_sessions"
PAYMENTS = "owner_payments"
CANCELLATIONS = "owner_payment_cancellations"
TABLES = (OWNERS, SESSIONS, PAYMENTS, CANCELLATIONS)
APPEND_ONLY = (PAYMENTS, CANCELLATIONS)
# Frozen copies of app.models (tests/test_migration_0026.py compares them).
METHOD_VALUES = "'cash', 'transfer', 'mobile_money', 'other'"
MAX_NOTE = 200
MIN_REASON = 5
DATE_FLOOR = "2020-01-01"
PHONE_E164 = (
    "substr(phone, 1, 1) = '+' AND length(phone) BETWEEN 9 AND 16 "
    "AND substr(phone, 2, 1) <> '0' AND rtrim(substr(phone, 2), '0123456789') = ''"
)
KEY_INDEX = "ix_owner_payments_request_key"
SQLITE_TRIGGERS = {
    f"trg_{table}_no_delete": (
        f"BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT, '{table} is never deleted'); END"
    )
    for table in APPEND_ONLY
} | {
    f"trg_{table}_no_update": (
        f"BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END"
    )
    for table in APPEND_ONLY
}
PG_SEARCH_PATH = "SET search_path = pg_catalog, public, pg_temp"
PG_OWNER_FUNCTION = (
    f"CREATE FUNCTION {OWNER_ID} RETURNS bigint LANGUAGE sql STABLE AS "
    "$$ SELECT CAST(NULLIF(current_setting('app.owner_id', true), '') AS bigint) $$"
)
PG_APPEND_FUNCTION = "owner_payments_append_only()"
PG_APPEND_FUNCTION_SQL = f"""
CREATE FUNCTION {PG_APPEND_FUNCTION} RETURNS trigger LANGUAGE plpgsql
{PG_SEARCH_PATH} AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'check_violation';
END $$"""
PG_TRIGGERS = {f"trg_{table}_append_only": table for table in APPEND_ONLY}
APP_ROLE_INSERT_POLICY = "owner_only_insert"  # created only when a separate app role exists
# The policies on tables that existed before: (table, name, statement).
EXISTING_POLICIES = (
    (
        "agencies",
        "owner_read",
        f"CREATE POLICY owner_read ON agencies FOR SELECT USING ({OWNER_BOUND})",
    ),
    (
        "agencies",
        "owner_update",
        f"CREATE POLICY owner_update ON agencies FOR UPDATE USING ({OWNER_BOUND}) "
        f"WITH CHECK ({OWNER_BOUND})",
    ),
    (
        "agencies",
        "owner_only_update",
        "CREATE POLICY owner_only_update ON agencies AS RESTRICTIVE FOR UPDATE "
        f"USING ({OWNER_BOUND}) WITH CHECK ({OWNER_BOUND})",
    ),
    ("users", "owner_read", f"CREATE POLICY owner_read ON users FOR SELECT USING ({OWNER_BOUND})"),
    (
        "user_sessions",
        "owner_read",
        f"CREATE POLICY owner_read ON user_sessions FOR SELECT USING ({OWNER_BOUND})",
    ),
)
NEW_POLICIES = (
    f"CREATE POLICY owner_login_lookup ON {OWNERS} FOR SELECT "
    "USING (phone = current_setting('app.owner_login_phone', true))",
    f"CREATE POLICY owner_self ON {OWNERS} USING (id = {OWNER_ID}) WITH CHECK (id = {OWNER_ID})",
    f"CREATE POLICY owner_session_lookup ON {SESSIONS} FOR SELECT "
    "USING (token_hash = current_setting('app.owner_session_token_hash', true))",
    f"CREATE POLICY owner_self ON {SESSIONS} USING (owner_id = {OWNER_ID}) "
    f"WITH CHECK (owner_id = {OWNER_ID})",
    f"CREATE POLICY owner_read ON {PAYMENTS} FOR SELECT USING ({OWNER_BOUND})",
    f"CREATE POLICY owner_insert ON {PAYMENTS} FOR INSERT "
    f"WITH CHECK (recorded_by_owner_id = {OWNER_ID})",
    f"CREATE POLICY owner_read ON {CANCELLATIONS} FOR SELECT USING ({OWNER_BOUND})",
    f"CREATE POLICY owner_insert ON {CANCELLATIONS} FOR INSERT "
    f"WITH CHECK (cancelled_by_owner_id = {OWNER_ID})",
)


def _check(table: str, name: str, sqltext: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(sqltext, name=op.f(f"ck_{table}_{name}"))


def _owner_fk(name: str, column: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint([column], [f"{OWNERS}.id"], name=op.f(name), ondelete="RESTRICT")


def _stamp(name: str) -> sa.Column[datetime]:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=NOW, nullable=False)


def _create_owners() -> None:
    t = OWNERS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("phone", sa.String(length=20), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=True),
        sa.Column("must_change_password", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        _stamp("created_at"),
        _stamp("updated_at"),
        _check(t, "phone_e164", PHONE_E164),
        _check(t, "display_name", "length(trim(display_name)) BETWEEN 1 AND 100"),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{t}")),
        sa.UniqueConstraint("phone", name=op.f("uq_platform_owners_phone")),
    )


def _create_sessions() -> None:
    t = SESSIONS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("owner_id", BIGINT_ID, nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("csrf_token", sa.String(length=64), nullable=False),
        _stamp("created_at"),
        _stamp("last_seen_at"),
        sa.Column("idle_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("absolute_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        _check(t, "token_hash_length", "length(token_hash) = 64"),
        _owner_fk("fk_owner_sessions_owner", "owner_id"),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{t}")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_owner_sessions_token_hash")),
    )


def _create_payments() -> None:
    t = PAYMENTS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("paid_on", sa.Date(), nullable=False),
        sa.Column("method", sa.String(length=16), nullable=False),
        sa.Column("period_from", sa.Date(), nullable=True),
        sa.Column("period_to", sa.Date(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("recorded_by_owner_id", BIGINT_ID, nullable=False),
        sa.Column("request_key", sa.String(length=64), nullable=True),
        _stamp("created_at"),
        _check(t, "amount_positive", "amount > 0"),
        _check(t, "currency_code", "length(currency) = 3 AND upper(currency) = currency"),
        _check(t, "method", f"method IN ({METHOD_VALUES})"),
        _check(t, "paid_on_floor", f"paid_on >= '{DATE_FLOOR}'"),
        _check(
            t,
            "period",
            "(period_from IS NULL AND period_to IS NULL) OR "
            "(period_from IS NOT NULL AND period_to IS NOT NULL AND period_from <= period_to)",
        ),
        _check(t, "note_length", f"note IS NULL OR length(trim(note)) BETWEEN 1 AND {MAX_NOTE}"),
        _check(
            t, "request_key_length", "request_key IS NULL OR length(request_key) BETWEEN 1 AND 64"
        ),
        sa.ForeignKeyConstraint(
            ["agency_id"],
            ["agencies.id"],
            name=op.f("fk_owner_payments_agency_id_agencies"),
            ondelete="RESTRICT",
        ),
        _owner_fk("fk_owner_payments_recorded_by", "recorded_by_owner_id"),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{t}")),
    )


def _create_cancellations() -> None:
    t = CANCELLATIONS
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("payment_id", BIGINT_ID, nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("cancelled_by_owner_id", BIGINT_ID, nullable=False),
        _stamp("created_at"),
        _check(t, "reason_length", f"length(trim(reason)) >= {MIN_REASON}"),
        sa.ForeignKeyConstraint(
            ["payment_id"],
            [f"{PAYMENTS}.id"],
            name=op.f("fk_owner_payment_cancellations_payment"),
            ondelete="RESTRICT",
        ),
        _owner_fk("fk_owner_payment_cancellations_cancelled_by", "cancelled_by_owner_id"),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{t}")),
        sa.UniqueConstraint("payment_id", name=op.f("uq_owner_payment_cancellations_payment")),
    )


def _create_tables() -> None:
    op.add_column("agencies", sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True))
    _create_owners()
    _create_sessions()
    _create_payments()
    _create_cancellations()
    op.create_index("ix_owner_sessions_owner", SESSIONS, ["owner_id"])
    op.create_index("ix_owner_payments_agency_paid_on", PAYMENTS, ["agency_id", "paid_on"])
    op.create_index("ix_owner_payments_paid_on", PAYMENTS, ["paid_on"])
    keyed = sa.column("request_key").is_not(None)
    op.create_index(
        KEY_INDEX,
        PAYMENTS,
        ["recorded_by_owner_id", "request_key"],
        unique=True,
        sqlite_where=keyed,
        postgresql_where=keyed,
    )


def _postgres_rules() -> None:
    op.execute(PG_OWNER_FUNCTION)
    op.execute(PG_APPEND_FUNCTION_SQL)
    for name, table in PG_TRIGGERS.items():
        op.execute(
            f"CREATE TRIGGER {name} BEFORE UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {PG_APPEND_FUNCTION}"
        )
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    for statement in NEW_POLICIES:
        op.execute(statement)
    for _table, _name, statement in EXISTING_POLICIES:
        op.execute(statement)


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
            ", ".join(("agencies", *TABLES)),
        )
        return
    op.execute(
        f"CREATE POLICY {APP_ROLE_INSERT_POLICY} ON agencies AS RESTRICTIVE FOR INSERT "
        f"TO {db_roles.quote_role(role)} WITH CHECK ({OWNER_BOUND})"
    )
    db_roles.apply_grants(bind, role, tables=("agencies", *TABLES))


def downgrade() -> None:
    bind = op.get_bind()
    postgres = bind.dialect.name == "postgresql"
    if postgres:
        role = db_roles.configured_role(bind, os.environ.get(ROLE_ENV_VAR, ""), must_exist=False)
        if role is not None:
            db_roles.revoke_table_grants(bind, role, TABLES)
            db_roles.set_table_privileges(bind, role, "agencies", db_roles.AGENCIES_BEFORE_0026)
        op.execute(f"DROP POLICY IF EXISTS {APP_ROLE_INSERT_POLICY} ON agencies")
        for table, name, _statement in reversed(EXISTING_POLICIES):
            op.execute(f"DROP POLICY {name} ON {table}")
    else:
        for name in SQLITE_TRIGGERS:
            op.execute(f"DROP TRIGGER {name}")
    # The new tables' policies, indexes and Postgres triggers go with them.
    for table in reversed(TABLES):
        op.drop_table(table)
    if postgres:
        op.execute(f"DROP FUNCTION {PG_APPEND_FUNCTION}")
        op.execute(f"DROP FUNCTION {OWNER_ID}")
        op.drop_column("agencies", "suspended_at")
    else:  # SQLite 3.35+ drops a column in place (no table rebuild under the foreign keys)
        op.execute("ALTER TABLE agencies DROP COLUMN suspended_at")

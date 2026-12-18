"""weekly advice: the AI's advice on a week's totals (phase H, H4)

Revision ID: 0025
Revises: 0023
Create Date: 2026-12-18 22:00:00.000000

NOTE: numbered 0025 because migration 0024 (client opening balances) is being written on another
branch at the same time; ``down_revision`` is to be set to ``"0024"`` when both are merged.

EXPAND-ONLY: one new table, nothing existing is touched, so the previous release keeps working on
this database (it never reads it).

* ``weekly_advice``: append-only. One row per advice the AI gave on one week of an agency
  (``week_start`` is its Monday), ``attempt`` 1 or 2 (one regeneration), unique per agency, week
  and attempt. ``text`` is the cleaned answer (1 to 2 000 characters), ``provisional`` says the
  week held a day not closed, ``model`` the model that wrote it, and who asked.

Never updated or deleted: triggers on both databases (the plpgsql function pins its
``search_path``), on top of the missing UPDATE and DELETE policies and grants. ``lock_timeout``
is 5 s.

Postgres: ENABLE and FORCE ROW LEVEL SECURITY; ``tenant_read`` and ``tenant_insert``. When
APP_DB_ROLE names an existing role, the privileges of ``db_roles.GRANTS`` on this table only are
granted.

THE DOWNGRADE IRREVERSIBLY DESTROYS every stored advice (it can be asked again, at a cost).
"""

import logging
import os
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app import db_roles
from app.db_roles import ROLE_ENV_VAR

revision: str = "0025"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

log = logging.getLogger("alembic.runtime.migration")

BIGINT_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
NOW = sa.func.now()
TENANT_ID = "app_current_agency_id()"
ADVICE = "weekly_advice"
TABLES = (ADVICE,)
# Frozen copies of app.models (tests/test_migration_0025.py compares them).
MAX_TEXT = 2000
ATTEMPTS = 2
DATE_FLOOR = "2020-01-01"
SQLITE_TRIGGERS = {
    f"trg_{ADVICE}_no_delete": (
        f"BEFORE DELETE ON {ADVICE} BEGIN SELECT RAISE(ABORT, '{ADVICE} is never deleted'); END"
    ),
    f"trg_{ADVICE}_no_update": (
        f"BEFORE UPDATE ON {ADVICE} BEGIN SELECT RAISE(ABORT, '{ADVICE} is append-only'); END"
    ),
}
PG_SEARCH_PATH = "SET search_path = pg_catalog, public, pg_temp"
PG_FUNCTIONS = {
    "weekly_advice_append_only()": f"""
CREATE FUNCTION weekly_advice_append_only() RETURNS trigger LANGUAGE plpgsql
{PG_SEARCH_PATH} AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'check_violation';
END $$""",
}
PG_TRIGGERS = {
    f"trg_{ADVICE}_append_only": (ADVICE, "BEFORE UPDATE OR DELETE", "weekly_advice_append_only()"),
}


def _check(name: str, sqltext: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(sqltext, name=op.f(f"ck_{ADVICE}_{name}"))


def _create_tables() -> None:
    op.create_table(
        ADVICE,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("week_start", sa.Date(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("provisional", sa.Boolean(), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("created_by_user_id", BIGINT_ID, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        _check("attempt", f"attempt BETWEEN 1 AND {ATTEMPTS}"),
        _check("text_length", f"length(text) BETWEEN 1 AND {MAX_TEXT}"),
        _check("week_floor", f"week_start >= '{DATE_FLOOR}'"),
        sa.ForeignKeyConstraint(
            ["agency_id"],
            ["agencies.id"],
            name=op.f(f"fk_{ADVICE}_agency_id_agencies"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["agency_id", "created_by_user_id"],
            ["users.agency_id", "users.id"],
            name=op.f("fk_weekly_advice_agency_user"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{ADVICE}")),
        sa.UniqueConstraint(
            "agency_id",
            "week_start",
            "attempt",
            name=op.f("uq_weekly_advice_agency_week_attempt"),
        ),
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
    # The policies and the Postgres trigger go with the table.
    for table in reversed(TABLES):
        op.drop_table(table)
    if postgres:
        for signature in reversed(PG_FUNCTIONS):
            op.execute(f"DROP FUNCTION {signature}")

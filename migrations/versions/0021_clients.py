"""clients, their merges, and the client of a sale (phase G, slice G1)

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-17 12:00:00.000000

EXPAND-ONLY: six new tables, nothing existing is touched, so the previous release keeps working.

* ``clients``: a direct client of the agency. ``seq`` is one running number per agency and
  ``code`` (``CU<yymm>-<sequence>``) is made from it; both unique per agency. ``merged_into_id``
  NULL means active. One active client per phone (partial unique index). ``request_key`` guards
  the « nouveau client » form against a double click.
* ``client_merges``: append-only, one row per client merged.
* ``sale_clients``: the client of a sale, at most one row per sale, with the version of the sale
  it was settled for, what the sale said (name key, phone) and, while it waits, the client
  suggested. The append-only ``sale_versions`` are not touched.
  It also names the remembered pair it was linked through (``via_alias_id``) and, while it
  waits, the client it belonged to before (``former_client_id``).
* ``client_aliases``: a name and phone pair a person confirmed for a client, or a client's former
  name (no phone). Never edited, only retired once (a trigger); one live pair per (name, phone).
* ``sale_client_events``: append-only history of every change of a link (ids and a reason code).
* ``client_alias_events``: append-only history of the remembered names (ids and an action).

EXISTING SALES ARE NOT READ OR WRITTEN HERE. A sale with no ``sale_clients`` row is work to do:
the application settles such sales in small batches, each in its own short transaction
(``app/client_links.py``). So this migration takes the same time whatever the number of sales.
The foreign keys take a brief SHARE ROW EXCLUSIVE lock on ``agencies``, ``users`` and ``sales``;
the new tables are empty, so there is nothing to validate.

A client keeps its identity: a BEFORE UPDATE trigger refuses a change of ``id``, ``agency_id``,
``seq``, ``code`` or ``created_at``, and un-merging, and a merge into a client that is itself merged. No row of these tables is ever deleted
(Postgres: no DELETE policy or grant; SQLite: triggers). ``lock_timeout`` is 5 s: the
foreign keys wait for no long transaction on ``sales``.

Postgres: ENABLE and FORCE ROW LEVEL SECURITY; ``tenant_read`` and ``tenant_insert`` on each
table, ``tenant_update`` on ``clients``, ``sale_clients`` and ``client_aliases`` (to retire one). When APP_DB_ROLE names an existing
role, the privileges of ``db_roles.GRANTS`` on these tables only are granted.

THE DOWNGRADE IRREVERSIBLY DESTROYS the clients, the merges and every attachment made by hand;
take a backup first. The sales themselves are not touched.
"""

import logging
import os
from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa
from alembic import op

from app import db_roles
from app.db_roles import ROLE_ENV_VAR

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

log = logging.getLogger("alembic.runtime.migration")

BIGINT_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
NOW = sa.func.now()
TENANT_ID = "app_current_agency_id()"
TABLES = (
    "clients", "client_merges", "client_aliases", "sale_clients", "sale_client_events",
    "client_alias_events",
)  # fmt: skip
UPDATABLE = ("clients", "sale_clients", "client_aliases")
APPEND_ONLY = ("client_merges", "sale_client_events", "client_alias_events")
PHONE_CHECK = (  # app.models.PHONE_E164_CHECK, frozen here
    "substr(phone, 1, 1) = '+' AND length(phone) BETWEEN 9 AND 16 "
    "AND substr(phone, 2, 1) <> '0' AND rtrim(substr(phone, 2), '0123456789') = ''"
)
STATUSES = (
    "'linked', 'same_phone', 'same_name', 'ambiguous', 'changed', 'no_name', 'failed', "
    "'not_direct', 'recheck'"
)
REASONS = (
    "'first', 'sale_changed', 'retry', 'attached', 'attached_new', 'error', 'via_alias', "
    "'pair_withdrawn', 'detached'"
)
ACTIONS = "'remembered', 'former_name', 'forgotten', 'moved', 'phone_changed', 'renamed'"
INDEXES = {
    "ix_clients_agency_name_key": ("clients", ["agency_id", "name_key"]),
    "ix_clients_agency_phone": ("clients", ["agency_id", "phone"]),
    "ix_clients_agency_merged_into": ("clients", ["agency_id", "merged_into_id"]),
    "ix_sale_clients_agency_client": ("sale_clients", ["agency_id", "client_id"]),
    "ix_sale_clients_agency_status": (
        "sale_clients",
        ["agency_id", "status", "suggested_client_id"],
    ),
    "ix_sale_clients_agency_via_alias": ("sale_clients", ["agency_id", "via_alias_id"]),
    "ix_sale_clients_agency_former": ("sale_clients", ["agency_id", "former_client_id"]),
    "ix_client_aliases_agency_client": ("client_aliases", ["agency_id", "client_id"]),
    "ix_sale_client_events_agency_sale": ("sale_client_events", ["agency_id", "sale_id"]),
    "ix_client_alias_events_agency_alias": ("client_alias_events", ["agency_id", "alias_id"]),
}
# A remembered name is never edited: only retired, once (then a new row if it moves).
ALIAS_FIXED = (
    "id", "agency_id", "client_id", "name", "name_key", "phone", "confirmed_by_user_id",
    "created_at",
)  # fmt: skip
ALIAS_MESSAGE = "a remembered name is only ever retired, once"
IDENTITY = ("id", "agency_id", "seq", "code", "created_at")
IDENTITY_MESSAGE = "a client keeps its code, and a merged client stays merged"
_UNMERGED = "(OLD.merged_into_id IS NOT NULL AND NEW.merged_into_id IS NULL)"
_INTO_MERGED = (  # the target of a merge is itself merged: a chain
    "(NEW.merged_into_id IS NOT NULL AND EXISTS (SELECT 1 FROM clients AS t "
    "WHERE t.agency_id = NEW.agency_id AND t.id = NEW.merged_into_id "
    "AND t.merged_into_id IS NOT NULL))"
)
_SQLITE_CHANGED = " OR ".join(f"NEW.{c} IS NOT OLD.{c}" for c in IDENTITY)
_PG_CHANGED = " OR ".join(f"NEW.{c} IS DISTINCT FROM OLD.{c}" for c in IDENTITY)
_RETIRED_AGAIN = "OLD.retired_at IS NOT NULL"  # a retired row never changes again
_SQLITE_ALIAS_CHANGED = " OR ".join(
    [f"NEW.{c} IS NOT OLD.{c}" for c in ALIAS_FIXED] + [_RETIRED_AGAIN]
)
_PG_ALIAS_CHANGED = " OR ".join(
    [f"NEW.{c} IS DISTINCT FROM OLD.{c}" for c in ALIAS_FIXED] + [_RETIRED_AGAIN]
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
        "trg_clients_identity": (
            f"BEFORE UPDATE ON clients WHEN {_SQLITE_CHANGED} OR {_UNMERGED} OR {_INTO_MERGED} BEGIN "
            f"SELECT RAISE(ABORT, '{IDENTITY_MESSAGE}'); END"
        ),
        "trg_client_aliases_fixed": (
            f"BEFORE UPDATE ON client_aliases WHEN {_SQLITE_ALIAS_CHANGED} BEGIN "
            f"SELECT RAISE(ABORT, '{ALIAS_MESSAGE}'); END"
        ),
    }
)
PG_FUNCTION = f"""
CREATE FUNCTION clients_keep_identity() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF {_PG_CHANGED} OR {_UNMERGED} OR {_INTO_MERGED} THEN
        RAISE EXCEPTION '{IDENTITY_MESSAGE}' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$"""
PG_ALIAS_FUNCTION = f"""
CREATE FUNCTION client_aliases_only_retire() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF {_PG_ALIAS_CHANGED} THEN
        RAISE EXCEPTION '{ALIAS_MESSAGE}' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$"""


def _check(table: str, name: str, sqltext: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(sqltext, name=op.f(f"ck_{table}_{name}"))


def _agency_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["agency_id"],
        ["agencies.id"],
        name=op.f(f"fk_{table}_agency_id_agencies"),
        ondelete="RESTRICT",
    )


def _composite_fk(name: str, column: str, target: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["agency_id", column],
        [f"{target}.agency_id", f"{target}.id"],
        name=op.f(name),
        ondelete="RESTRICT",
    )


def _stamp(name: str) -> sa.Column[datetime]:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=NOW, nullable=False)


def _create_clients() -> None:
    t = "clients"
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(length=24), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("name_key", sa.String(length=480), nullable=False),
        sa.Column("phone", sa.String(length=20), nullable=True),
        sa.Column("merged_into_id", BIGINT_ID, nullable=True),
        sa.Column("edited_by_user_id", BIGINT_ID, nullable=True),
        sa.Column("request_key", sa.String(length=64), nullable=True),
        _stamp("created_at"),
        _stamp("updated_at"),
        _check(t, "seq_positive", "seq >= 1"),
        _check(t, "code_format", "substr(code, 1, 2) = 'CU' AND length(code) BETWEEN 11 AND 24"),
        _check(t, "name_nonempty", "length(trim(name)) >= 1"),
        _check(t, "name_key_nonempty", "name_key <> ''"),
        _check(t, "phone_e164", f"phone IS NULL OR ({PHONE_CHECK})"),
        _check(t, "not_into_itself", "merged_into_id IS NULL OR merged_into_id <> id"),
        _check(
            t,
            "request_key_length",
            "request_key IS NULL OR length(request_key) BETWEEN 1 AND 64",
        ),
        _agency_fk(t),
        _composite_fk("fk_clients_agency_merged_into", "merged_into_id", "clients"),
        _composite_fk("fk_clients_agency_edited_by", "edited_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_clients")),
        sa.UniqueConstraint("agency_id", "id", name=op.f("uq_clients_agency_id_id")),
        sa.UniqueConstraint("agency_id", "seq", name=op.f("uq_clients_agency_seq")),
        sa.UniqueConstraint("agency_id", "code", name=op.f("uq_clients_agency_code")),
    )


def _create_merges() -> None:
    t = "client_merges"
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("merged_client_id", BIGINT_ID, nullable=False),
        sa.Column("kept_client_id", BIGINT_ID, nullable=False),
        sa.Column("merged_by_user_id", BIGINT_ID, nullable=False),
        _stamp("created_at"),
        _check(t, "two_clients", "merged_client_id <> kept_client_id"),
        _agency_fk(t),
        _composite_fk("fk_client_merges_agency_merged", "merged_client_id", "clients"),
        _composite_fk("fk_client_merges_agency_kept", "kept_client_id", "clients"),
        _composite_fk("fk_client_merges_agency_merged_by", "merged_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_merges")),
        sa.UniqueConstraint(
            "agency_id", "merged_client_id", name=op.f("uq_client_merges_agency_merged")
        ),
    )


def _create_links() -> None:
    t = "sale_clients"
    op.create_table(
        t,
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("sale_id", BIGINT_ID, nullable=False, autoincrement=False),
        sa.Column("client_id", BIGINT_ID, nullable=True),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("sale_version", sa.Integer(), nullable=False),
        sa.Column("chosen_by_user_id", BIGINT_ID, nullable=True),
        sa.Column("suggested_client_id", BIGINT_ID, nullable=True),
        sa.Column("name_key", sa.String(length=480), nullable=True),
        sa.Column("phone", sa.String(length=20), nullable=True),
        sa.Column("via_alias_id", BIGINT_ID, nullable=True),
        sa.Column("former_client_id", BIGINT_ID, nullable=True),
        _stamp("updated_at"),
        _check(t, "status", f"status IN ({STATUSES})"),
        _check(t, "client_iff_linked", "(status = 'linked') = (client_id IS NOT NULL)"),
        _check(t, "chosen_is_linked", "chosen_by_user_id IS NULL OR status = 'linked'"),
        _check(t, "sale_version_nonneg", "sale_version >= 0"),
        _check(t, "suggestion_is_waiting", "suggested_client_id IS NULL OR status <> 'linked'"),
        _check(t, "phone_e164", f"phone IS NULL OR ({PHONE_CHECK})"),
        _check(
            t,
            "via_alias_is_automatic",
            "via_alias_id IS NULL OR (status = 'linked' AND chosen_by_user_id IS NULL)",
        ),
        _check(t, "former_is_waiting", "former_client_id IS NULL OR status <> 'linked'"),
        _agency_fk(t),
        _composite_fk("fk_sale_clients_agency_sale", "sale_id", "sales"),
        _composite_fk("fk_sale_clients_agency_client", "client_id", "clients"),
        _composite_fk("fk_sale_clients_agency_chosen_by", "chosen_by_user_id", "users"),
        _composite_fk("fk_sale_clients_agency_suggested", "suggested_client_id", "clients"),
        _composite_fk("fk_sale_clients_agency_via_alias", "via_alias_id", "client_aliases"),
        _composite_fk("fk_sale_clients_agency_former", "former_client_id", "clients"),
        sa.PrimaryKeyConstraint("agency_id", "sale_id", name=op.f("pk_sale_clients")),
    )


def _create_aliases() -> None:
    t = "client_aliases"
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("client_id", BIGINT_ID, nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("name_key", sa.String(length=480), nullable=False),
        sa.Column("phone", sa.String(length=20), nullable=True),
        sa.Column("confirmed_by_user_id", BIGINT_ID, nullable=False),
        _stamp("created_at"),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retired_by_user_id", BIGINT_ID, nullable=True),
        _check(t, "name_nonempty", "length(trim(name)) >= 1"),
        _check(t, "name_key_nonempty", "name_key <> ''"),
        _check(t, "phone_e164", f"phone IS NULL OR ({PHONE_CHECK})"),
        _check(t, "retired_by_whom", "(retired_at IS NULL) = (retired_by_user_id IS NULL)"),
        _agency_fk(t),
        _composite_fk("fk_client_aliases_agency_client", "client_id", "clients"),
        _composite_fk("fk_client_aliases_agency_confirmed_by", "confirmed_by_user_id", "users"),
        _composite_fk("fk_client_aliases_agency_retired_by", "retired_by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_aliases")),
        sa.UniqueConstraint("agency_id", "id", name=op.f("uq_client_aliases_agency_id_id")),
    )


def _create_alias_events() -> None:
    t = "client_alias_events"
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("alias_id", BIGINT_ID, nullable=False),
        sa.Column("client_id", BIGINT_ID, nullable=False),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("by_user_id", BIGINT_ID, nullable=False),
        _stamp("created_at"),
        _check(t, "action", f"action IN ({ACTIONS})"),
        _agency_fk(t),
        _composite_fk("fk_client_alias_events_agency_alias", "alias_id", "client_aliases"),
        _composite_fk("fk_client_alias_events_agency_client", "client_id", "clients"),
        _composite_fk("fk_client_alias_events_agency_by", "by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_alias_events")),
    )


def _create_events() -> None:
    t = "sale_client_events"
    op.create_table(
        t,
        sa.Column("id", BIGINT_ID, nullable=False),
        sa.Column("agency_id", sa.Integer(), nullable=False),
        sa.Column("sale_id", BIGINT_ID, nullable=False),
        sa.Column("sale_version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("client_id", BIGINT_ID, nullable=True),
        sa.Column("from_client_id", BIGINT_ID, nullable=True),
        sa.Column("reason", sa.String(length=16), nullable=False),
        sa.Column("by_user_id", BIGINT_ID, nullable=True),
        _stamp("created_at"),
        _check(t, "status", f"status IN ({STATUSES})"),
        _check(t, "reason", f"reason IN ({REASONS})"),
        _agency_fk(t),
        _composite_fk("fk_sale_client_events_agency_sale", "sale_id", "sales"),
        _composite_fk("fk_sale_client_events_agency_client", "client_id", "clients"),
        _composite_fk("fk_sale_client_events_agency_from", "from_client_id", "clients"),
        _composite_fk("fk_sale_client_events_agency_by", "by_user_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sale_client_events")),
    )


def _create_tables() -> None:
    _create_clients()
    _create_merges()
    _create_aliases()  # before the links: a link names the pair it came through
    _create_links()
    _create_events()
    _create_alias_events()
    for name, (table, columns) in INDEXES.items():
        op.create_index(name, table, columns)
    for name, columns, where in (
        ("ix_client_aliases_live_pair", ["agency_id", "name_key", "phone"], "is_not"),
        ("ix_client_aliases_live_name", ["agency_id", "name_key", "client_id"], "is_"),
    ):
        live = sa.and_(getattr(sa.column("phone"), where)(None), sa.column("retired_at").is_(None))
        op.create_index(
            name,
            "client_aliases",
            columns,
            unique=True,
            sqlite_where=live,
            postgresql_where=live,
        )
    active_phone = sa.and_(sa.column("phone").is_not(None), sa.column("merged_into_id").is_(None))
    op.create_index(
        "ix_clients_one_active_phone",
        "clients",
        ["agency_id", "phone"],
        unique=True,
        sqlite_where=active_phone,
        postgresql_where=active_phone,
    )
    op.create_index(
        "ix_clients_request_key",
        "clients",
        ["agency_id", "request_key"],
        unique=True,
        sqlite_where=sa.column("request_key").is_not(None),
        postgresql_where=sa.column("request_key").is_not(None),
    )


def _postgres_rules() -> None:
    op.execute(PG_FUNCTION)
    op.execute(
        "CREATE TRIGGER trg_clients_identity BEFORE UPDATE ON clients "
        "FOR EACH ROW EXECUTE FUNCTION clients_keep_identity()"
    )
    op.execute(PG_ALIAS_FUNCTION)
    op.execute(
        "CREATE TRIGGER trg_client_aliases_fixed BEFORE UPDATE ON client_aliases "
        "FOR EACH ROW EXECUTE FUNCTION client_aliases_only_retire()"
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
    if bind.dialect.name == "postgresql":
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
    # Policies, indexes (and on Postgres the trigger) go with their tables.
    for table in reversed(TABLES):
        op.drop_table(table)
    if postgres:
        op.execute("DROP FUNCTION clients_keep_identity()")
        op.execute("DROP FUNCTION client_aliases_only_retire()")

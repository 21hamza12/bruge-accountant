"""The application's database role (``APP_DB_ROLE``): validation, privilege guard and grants.

Migration 0003 and the ``grant-app-role`` command grant privileges to that role. DDL cannot take
bind parameters, so the role name is checked against a strict pattern and then always
double-quoted as an identifier; table and schema names are quoted the same way. The pattern
forbids quotes and every other special character, so quoting can never be broken out of. This is
the only module allowed to build raw DDL statements: a code guard test enforces it.

Which schema: the grants name the schema the tables actually live in (``current_schema()`` of
the connection, where Alembic created them), not the literal ``public``. The one statement that
does say ``public`` on purpose is ``HARDENING``: that is the schema PostgreSQL 14 and older give
``CREATE`` to every user (the pseudo-role ``PUBLIC``) in, and it is the same schema everywhere.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import (
    DDL,
    Boolean,
    Connection,
    Engine,
    String,
    column,
    func,
    select,
    table,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SQLAlchemyError

ROLE_ENV_VAR = "APP_DB_ROLE"
_ROLE_RE = re.compile(r"[a-z_][a-z0-9_]{0,62}")

# table -> privileges for the app role. Read-only: alembic_version. DELETE exists
# only where a narrow policy limits it: sessions and temporary passwords (purge and revocation),
# audit events (the 400-day retention policy), sign links and rate limit buckets. Never on
# tickets, uploads, users or agencies. A test fails when a table is missing here and from
# GRANT_EXEMPT, so a future table cannot silently go without a decision.
GRANTS = {
    # Phase I (migration 0026): the platform owner adds agencies from the web (INSERT, still
    # through ``tenant_isolation``: id = the bound tenant) and suspends them (UPDATE, which the
    # RESTRICTIVE ``owner_only_update`` policy allows under the owner binding only). Was SELECT.
    "agencies": "SELECT, INSERT, UPDATE",
    "alembic_version": "SELECT",
    "uploads": "SELECT, INSERT, UPDATE",
    "tickets": "SELECT, INSERT, UPDATE",
    "users": "SELECT, INSERT, UPDATE",
    "temporary_passwords": "SELECT, INSERT, UPDATE, DELETE",
    "staff_sign_links": "SELECT, INSERT, UPDATE, DELETE",
    "user_sessions": "SELECT, INSERT, UPDATE, DELETE",
    "rate_limit_buckets": "SELECT, INSERT, UPDATE, DELETE",
    "audit_events": "SELECT, INSERT, DELETE",
    # Append-only snapshot of every upload (migration 0006): never updated, never deleted.
    "amadeus_lines": "SELECT, INSERT",
    # Phase B3 (migration 0007). Partner fees are append-only: no UPDATE, no DELETE.
    "partners": "SELECT, INSERT, UPDATE",
    "partner_fees": "SELECT, INSERT",
    # Phase B4 (migration 0008). Days are mutable; their events and the sale versions are
    # append-only. ``sale_tickets`` is the one table of the phase with DELETE: it holds the
    # current membership of a sale, and removing a ticket (or voiding the sale) must free its
    # number; the history of what was there is in ``sale_versions``.
    "report_days": "SELECT, INSERT, UPDATE",
    "day_events": "SELECT, INSERT",
    "sales": "SELECT, INSERT, UPDATE",
    "sale_tickets": "SELECT, INSERT, DELETE",
    "sale_versions": "SELECT, INSERT",
    # Phase B10 (migration 0012): the stored TJQ APRES of each close, append-only.
    "day_exports": "SELECT, INSERT",
    # Phase B8 (migration 0011). A run is append-only. A flag is never deleted: only its status
    # (and the facts that follow the ticket) change, through ``app/flags.py``.
    "comparison_runs": "SELECT, INSERT",
    "comparison_flags": "SELECT, INSERT, UPDATE",
    # Phase B6 (migration 0010). Alias proposals are decided in place: no DELETE.
    "partner_aliases": "SELECT, INSERT, UPDATE",
    # Phase B9 (migration 0013). Decisions and acknowledgements are append-only.
    "flag_decisions": "SELECT, INSERT",
    "day_acknowledgements": "SELECT, INSERT",
    # Phase D (migration 0014). Usage is append-only. The web only reads the agency's AI settings;
    # the ``ai-budget`` command writes them with the owner connection.
    "ai_usage": "SELECT, INSERT",
    "agency_ai_settings": "SELECT",
    # Phase E (migration 0015). The chat is append-only: no UPDATE, no DELETE.
    "chat_messages": "SELECT, INSERT",
    # Phase F (migration 0017). Closing a period is an UPDATE of its open row (the policy matches
    # open rows only: a closed one never changes); no DELETE. Lines, decisions and payments are
    # append-only.
    "partner_periods": "SELECT, INSERT, UPDATE",
    "partner_entries": "SELECT, INSERT",
    "partner_entry_decisions": "SELECT, INSERT",
    "partner_payments": "SELECT, INSERT",
    # Phase F3 (migration 0018). The agency's details: one row, saved again by the manager (an
    # UPDATE of the tenant's own row); never deleted.
    "agency_details": "SELECT, INSERT, UPDATE",
    # Phase G1 (migration 0021). A client and the link of a sale change in place and are never
    # deleted (a client's code is never reused); a merge and the link history are append-only.
    # A remembered name is only retired (an UPDATE a trigger limits); its history is append-only.
    "clients": "SELECT, INSERT, UPDATE",
    "client_merges": "SELECT, INSERT",
    "sale_clients": "SELECT, INSERT, UPDATE",
    "client_aliases": "SELECT, INSERT, UPDATE",
    "sale_client_events": "SELECT, INSERT",
    "client_alias_events": "SELECT, INSERT",
    # Phase G2 (migration 0022). Payments, refunds, cancellations and decisions are
    # append-only; a ticked sale is only withdrawn (an UPDATE a trigger limits). Nothing is ever
    # deleted.
    "client_payments": "SELECT, INSERT",
    "client_payment_choices": "SELECT, INSERT, UPDATE",
    "client_refunds": "SELECT, INSERT",
    "client_payment_cancellations": "SELECT, INSERT",
    "client_account_decisions": "SELECT, INSERT",
    # Phase G3 (migration 0023). Invoices, their lines, credit note requests, decisions and
    # credit notes are append-only; a sale held by an invoice is only released (an UPDATE a
    # trigger limits). Nothing is ever deleted.
    "client_invoices": "SELECT, INSERT",
    "client_invoice_lines": "SELECT, INSERT",
    "client_invoice_sales": "SELECT, INSERT, UPDATE",
    "client_credit_note_requests": "SELECT, INSERT",
    "client_credit_note_decisions": "SELECT, INSERT",
    "client_credit_notes": "SELECT, INSERT",
    # Phase G6 (migration 0024). Opening balances, the manager's decisions on them and their
    # cancellations are append-only. Nothing is ever deleted.
    "client_opening_balances": "SELECT, INSERT",
    "client_opening_balance_decisions": "SELECT, INSERT",
    "client_opening_balance_cancellations": "SELECT, INSERT",
    # Phase H4 (migration 0025). The weekly advice is append-only (a regeneration is a new row).
    "weekly_advice": "SELECT, INSERT",
    # Phase I (migration 0026): the platform owner. The web never creates an owner (the
    # ``create-owner`` command does, with the owner connection): it reads and updates the owner's
    # own row (password change). Sessions are written and revoked, never deleted by the web.
    # Payments to the owner and their cancellations are append-only.
    "platform_owners": "SELECT, UPDATE",
    "owner_sessions": "SELECT, INSERT, UPDATE",
    "owner_payments": "SELECT, INSERT",
    "owner_payment_cancellations": "SELECT, INSERT",
}
# What the app role held on ``agencies`` before migration 0026: its downgrade puts this back.
AGENCIES_BEFORE_0026 = "SELECT"
# The tables migration 0003 grants on, frozen. 0003 passes this to ``apply_grants`` instead of
# relying on GRANTS, which later phases extend: a fresh ``alembic upgrade head`` runs 0003 before
# those tables exist, and a GRANT on a missing table fails. Never edit this list; a later
# migration grants on its own tables (``apply_grants(bind, role, tables=(...))``).
MIGRATION_0003_TABLES: tuple[str, ...] = (
    "agencies",
    "alembic_version",
    "uploads",
    "tickets",
    "users",
    "temporary_passwords",
    "staff_sign_links",
    "user_sessions",
    "rate_limit_buckets",
    "audit_events",
)
# Migration 0026 gives the app role INSERT on ``agencies`` for the owner's page, held back by a
# RESTRICTIVE policy for that role: an agency is inserted only under the platform owner's
# binding. ``apply_grants`` creates or refreshes it for the role it grants (``grant-app-role`` on
# a role created later), once the owner's binding function of 0026 exists.
OWNER_INSERT_POLICY = "owner_only_insert"
OWNER_INSERT_CHECK = "app_current_owner_id() IS NOT NULL"
OWNER_BINDING_FUNCTION = "app_current_owner_id()"
# Tables deliberately given no privileges at all (with the reason, when there are any).
GRANT_EXEMPT: frozenset[str] = frozenset()

HARDENING = "REVOKE CREATE ON SCHEMA public FROM PUBLIC"

_PG_ROLES = table(
    "pg_roles",
    column("rolname", String),
    column("rolsuper", Boolean),
    column("rolbypassrls", Boolean),
)
_PG_POLICIES = table(
    "pg_policies",
    column("schemaname", String),
    column("tablename", String),
    column("policyname", String),
    column("roles", postgresql.ARRAY(String)),
)
_log = logging.getLogger("alembic.runtime.migration")
_PREPARER = postgresql.dialect().identifier_preparer  # type: ignore[no-untyped-call]


class PrivilegedRoleError(RuntimeError):
    """The database role is a superuser or has BYPASSRLS, so row-level security would not apply."""


def validate_role_name(name: str) -> str:
    """Return ``name`` if it is a plain lowercase Postgres role name, else raise ValueError."""
    if not isinstance(name, str):
        raise TypeError("the role name must be a str")
    if _ROLE_RE.fullmatch(name) is None:
        # The value itself is not echoed: it may be hostile, or a secret typed in the wrong box.
        raise ValueError(
            f"{ROLE_ENV_VAR} must be 1-63 characters: lowercase letters, digits and underscores, "
            "not starting with a digit"
        )
    return name


def quote_role(name: str) -> str:
    """The role name as a double-quoted SQL identifier (validated first)."""
    return '"' + validate_role_name(name) + '"'


def _quote(identifier: str) -> str:
    return _PREPARER.quote_identifier(identifier)


# --- the privileged-role guard -------------------------------------------------------------


def describe_privilege_problem(name: str, *, superuser: bool, bypassrls: bool) -> str | None:
    """A sentence naming why the role skips row-level security, or None for a plain role."""
    kinds = []
    if superuser:
        kinds.append("is a superuser")
    if bypassrls:
        kinds.append("has BYPASSRLS")
    if not kinds:
        return None
    return f"role {name!r} {' and '.join(kinds)}, so row-level security would not apply to it"


def role_privilege_problem(connection: Connection, role: str | None = None) -> str | None:
    """Why ``role`` (default: the connected user) skips row-level security, or None if it does
    not. A role that does not exist is reported as a problem too."""
    wanted = _PG_ROLES.c.rolname == (func.current_user() if role is None else role)
    row = connection.execute(
        select(_PG_ROLES.c.rolname, _PG_ROLES.c.rolsuper, _PG_ROLES.c.rolbypassrls).where(wanted)
    ).first()
    if row is None:
        return f"role {role!r} does not exist"
    return describe_privilege_problem(
        row.rolname, superuser=row.rolsuper, bypassrls=row.rolbypassrls
    )


def privileged_startup_message(problem: str) -> str:
    return (
        f"{problem}. In production DATABASE_URL must name a plain role: not a superuser and "
        "without BYPASSRLS (see docs/runbook.md section 3). Refusing to start."
    )


def check_connecting_role(engine: Engine) -> str | None:
    """The problem with the role this engine connects as, or None. A server that cannot be
    reached is not a verdict (the health check reports it), so that too returns None."""
    if engine.dialect.name != "postgresql":
        return None
    try:
        with engine.connect() as connection:
            return role_privilege_problem(connection)
    except SQLAlchemyError:
        return None


# --- grants ---------------------------------------------------------------------------------


def grant_statements(role: str, schema: str, tables: Iterable[str] | None = None) -> list[str]:
    """GRANT statements for ``role`` on the tables in ``schema`` (all identifiers quoted).

    ``tables`` limits the statements to those tables (each must be in GRANTS, which says what the
    role may do on it); the default is every table in GRANTS."""
    who, where = quote_role(role), _quote(schema)
    names = list(GRANTS) if tables is None else list(tables)
    unknown = [name for name in names if name not in GRANTS]
    if unknown:
        raise ValueError(f"no grants are defined for: {', '.join(sorted(unknown))}")
    statements = [f"GRANT USAGE ON SCHEMA {where} TO {who}"]
    statements += [f"GRANT {GRANTS[name]} ON {where}.{_quote(name)} TO {who}" for name in names]
    statements.append(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {where} TO {who}")
    return statements


def revoke_statements(role: str, schema: str, tables: Iterable[str] | None = None) -> list[str]:
    """REVOKE statements for ``role``: every table of the schema, or only ``tables``. Sequences
    and the schema are always included (their grants are not tracked per table)."""
    who, where = quote_role(role), _quote(schema)
    if tables is None:
        on_tables = [f"REVOKE ALL ON ALL TABLES IN SCHEMA {where} FROM {who}"]
    else:
        on_tables = [f"REVOKE ALL ON {where}.{_quote(name)} FROM {who}" for name in tables]
    return [
        *on_tables,
        f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {where} FROM {who}",
        f"REVOKE USAGE ON SCHEMA {where} FROM {who}",
    ]


def _current_schema(connection: Connection) -> str:
    schema: Any = connection.scalar(select(func.current_schema()))
    if not schema:
        raise RuntimeError("the connection has no current schema (empty search_path)")
    return str(schema)


def assert_grantable(connection: Connection, role: str) -> None:
    """The role exists and does not skip row-level security; raises otherwise."""
    validate_role_name(role)
    exists = connection.scalar(select(func.count()).where(_PG_ROLES.c.rolname == role))
    if not exists:
        raise RuntimeError(
            f"{ROLE_ENV_VAR} names the role {role!r}, which does not exist. Create it first "
            f"(CREATE ROLE {role} LOGIN ...), or unset {ROLE_ENV_VAR} for single-role mode."
        )
    problem = role_privilege_problem(connection, role)
    if problem is not None:
        raise PrivilegedRoleError(f"{ROLE_ENV_VAR}: {problem}")


def configured_role(connection: Connection, raw: str, *, must_exist: bool) -> str | None:
    """The validated role named by ``raw`` (the ``APP_DB_ROLE`` value, which the migration reads:
    only app/settings.py reads the environment inside ``app``), or None for single-role mode
    (blank or, on a downgrade, a role that no longer exists). With ``must_exist`` (an upgrade)
    the role must exist and must not skip row-level security; otherwise this raises."""
    raw = raw.strip()
    if not raw:
        return None
    role = validate_role_name(raw)
    exists = connection.execute(select(_PG_ROLES.c.rolname).where(_PG_ROLES.c.rolname == role))
    if exists.scalar() is None:
        if must_exist:
            raise RuntimeError(
                f"{ROLE_ENV_VAR} names the role {role!r}, which does not exist. Create it first "
                f"(CREATE ROLE {role} LOGIN ...), or unset {ROLE_ENV_VAR} for single-role mode."
            )
        _log.warning("%s=%s does not exist; no privileges to revoke from it.", ROLE_ENV_VAR, role)
        return None
    if must_exist:
        problem = role_privilege_problem(connection, role)
        if problem is not None:
            raise RuntimeError(f"{ROLE_ENV_VAR}: {problem}")
    return role


def owner_insert_policy_statement(role: str, schema: str, existing: Sequence[str] | None) -> str:
    """The statement that makes ``owner_only_insert`` hold back ``role``: CREATE it when the
    policy does not exist (``existing`` is None), otherwise ALTER it to the roles it already
    names plus ``role``, with the same check (so running it again changes nothing)."""
    who = quote_role(role)
    target = f"{_quote(schema)}.{_quote('agencies')}"
    if existing is None:
        return (
            f"CREATE POLICY {OWNER_INSERT_POLICY} ON {target} AS RESTRICTIVE FOR INSERT "
            f"TO {who} WITH CHECK ({OWNER_INSERT_CHECK})"
        )
    names = [name for name in existing if name != role]
    kept = ["PUBLIC" if name == "public" else _quote(name) for name in names]
    roles = ", ".join([*kept, who])
    return (
        f"ALTER POLICY {OWNER_INSERT_POLICY} ON {target} TO {roles} "
        f"WITH CHECK ({OWNER_INSERT_CHECK})"
    )


def _ensure_owner_insert_policy(connection: Connection, role: str, schema: str) -> None:
    """Create or refresh ``owner_only_insert`` for ``role``; nothing before migration 0026 (no
    owner binding function yet) or when there is no ``agencies`` table."""
    ready = connection.execute(
        select(
            func.to_regclass(f"{_quote(schema)}.agencies").is_not(None)
            & func.to_regprocedure(OWNER_BINDING_FUNCTION).is_not(None)
        )
    ).scalar()
    if not ready:
        return
    found = connection.execute(
        select(_PG_POLICIES.c.roles).where(
            _PG_POLICIES.c.schemaname == schema,
            _PG_POLICIES.c.tablename == "agencies",
            _PG_POLICIES.c.policyname == OWNER_INSERT_POLICY,
        )
    ).first()
    existing = None if found is None else [str(name) for name in found[0]]
    statement = owner_insert_policy_statement(role, schema, existing)
    connection.execute(DDL(statement))  # type: ignore[no-untyped-call]


def apply_grants(connection: Connection, role: str, tables: Iterable[str] | None = None) -> None:
    """Give ``role`` the privileges of GRANTS, on every table or only on ``tables``. Idempotent:
    safe to run again, for a role created after migration 0003 or to repair one that lost its
    grants. A migration passes its own tables, because GRANTS also names tables that a later
    migration creates. When ``agencies`` is granted (it is in GRANTS with INSERT since 0026),
    the RESTRICTIVE ``owner_only_insert`` policy is created or refreshed for ``role`` too, so a
    role granted after migration 0026 ran is held back like the one that existed then."""
    assert_grantable(connection, role)
    schema = _current_schema(connection)
    names = list(GRANTS) if tables is None else list(tables)
    for statement in (HARDENING, *grant_statements(role, schema, names)):
        connection.execute(DDL(statement))  # type: ignore[no-untyped-call]
    if "agencies" in names:
        _ensure_owner_insert_policy(connection, role, schema)


def revoke_grants(connection: Connection, role: str, tables: Iterable[str] | None = None) -> None:
    schema = _current_schema(connection)
    for statement in revoke_statements(role, schema, tables):
        connection.execute(DDL(statement))  # type: ignore[no-untyped-call]


def revoke_table_grants(connection: Connection, role: str, tables: Iterable[str]) -> None:
    """Take ``role``'s privileges on ``tables`` only. Unlike ``revoke_grants`` it leaves the
    schema and the sequences alone: for a migration that is undone while the older tables (and
    the role's access to them) stay."""
    schema = _current_schema(connection)
    who, where = quote_role(role), _quote(schema)
    for name in tables:
        connection.execute(DDL(f"REVOKE ALL ON {where}.{_quote(name)} FROM {who}"))  # type: ignore[no-untyped-call]


_PRIVILEGE_WORDS = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE"})


def set_table_privileges(
    connection: Connection, role: str, table_name: str, privileges: str
) -> None:
    """Replace ``role``'s privileges on one table by exactly ``privileges`` (plain words of
    SELECT, INSERT, UPDATE, DELETE). For a downgrade that gives a table back the privileges it had
    before (migration 0026 on ``agencies``)."""
    words = [word.strip() for word in privileges.split(",")]
    if not words or any(word not in _PRIVILEGE_WORDS for word in words):
        raise ValueError(f"unexpected privileges: {privileges!r}")
    schema = _current_schema(connection)
    who, where = quote_role(role), _quote(schema)
    target = f"{where}.{_quote(table_name)}"
    connection.execute(DDL(f"REVOKE ALL ON {target} FROM {who}"))  # type: ignore[no-untyped-call]
    connection.execute(DDL(f"GRANT {', '.join(words)} ON {target} TO {who}"))  # type: ignore[no-untyped-call]


# --- clear-agency-data: the delete guards, lifted for one transaction -----------------------
#
# The append-only tables refuse every DELETE: on Postgres they have no DELETE policy (FORCE row
# level security applies the policies to the table owner too) and some have a trigger that
# raises; on SQLite (development and tests) a BEFORE DELETE trigger aborts. ``python -m app
# clear-agency-data`` must still empty one agency, so, INSIDE ITS OWN TRANSACTION and as the
# owner of the tables, it lifts exactly those guards on the cleared tables, deletes, and puts
# them back before the commit:
#
# * Postgres: a temporary PERMISSIVE ``FOR DELETE`` policy for the connected role only, true for
#   the bound tenant's rows only (``agency_id = app_current_agency_id()``); and ``DISABLE
#   TRIGGER`` for the user triggers that fire on DELETE. DDL is transactional on Postgres and
#   ALTER TABLE / CREATE POLICY lock the table, so no other session ever sees the guards lifted:
#   it waits, then sees them back (or, on a rollback, never changed). Only the table owner may
#   run these statements, so the application role (not the owner) cannot.
# * SQLite: the BEFORE DELETE triggers are dropped and created again from their own SQL text.
#
# Row-level security stays ENABLEd and FORCEd throughout, no constraint is disabled, and no
# privilege of any role changes.

CLEAR_POLICY = "bruge_clear_agency_data"
_TRIGGER_TYPE_DELETE = 8  # bit of pg_trigger.tgtype (src/include/catalog/pg_trigger.h)
_TABLE_RE = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_SQLITE_DELETE_TRIGGER = re.compile(
    r"\s*CREATE\s+TRIGGER\s+(?:IF\s+NOT\s+EXISTS\s+)?\S+\s+(?:BEFORE\s+|AFTER\s+|INSTEAD\s+OF\s+)?"
    r"DELETE\s+ON\s",
    re.IGNORECASE,
)

_PG_TRIGGER = table(
    "pg_trigger",
    column("tgrelid"),
    column("tgname", String),
    column("tgtype"),
    column("tgenabled", String),
    column("tgisinternal", Boolean),
    schema="pg_catalog",
)
_PG_CLASS = table(
    "pg_class", column("oid"), column("relname", String), column("relnamespace"),
    schema="pg_catalog",
)  # fmt: skip
_PG_NAMESPACE = table("pg_namespace", column("oid"), column("nspname", String), schema="pg_catalog")
_SQLITE_MASTER = table(
    "sqlite_master",
    column("type", String),
    column("name", String),
    column("tbl_name", String),
    column("sql", String),
)


@dataclass(frozen=True)
class LiftedGuards:
    """What ``lift_delete_guards`` changed, for ``restore_delete_guards``. ``triggers``: (table,
    trigger, how to restore it: Postgres ``O`` or ``A`` (its ``tgenabled``), SQLite its SQL)."""

    dialect: str
    policy_tables: tuple[str, ...]
    triggers: tuple[tuple[str, str, str], ...]


def _check_tables(tables: Iterable[str]) -> list[str]:
    names = sorted(set(tables))
    bad = [name for name in names if _TABLE_RE.fullmatch(name) is None]
    if bad:
        raise ValueError("unexpected table names")
    return names


def _execute_ddl(connection: Connection, statement: str) -> None:
    # DDL applies %-formatting to its text: a literal % must be doubled.
    connection.execute(DDL(statement.replace("%", "%%")))  # type: ignore[no-untyped-call]


def _pg_delete_triggers(
    connection: Connection, schema: str, tables: Sequence[str]
) -> list[tuple[str, str, str]]:
    rows = connection.execute(
        select(_PG_CLASS.c.relname, _PG_TRIGGER.c.tgname, _PG_TRIGGER.c.tgenabled)
        .select_from(
            _PG_TRIGGER.join(_PG_CLASS, _PG_CLASS.c.oid == _PG_TRIGGER.c.tgrelid).join(
                _PG_NAMESPACE, _PG_NAMESPACE.c.oid == _PG_CLASS.c.relnamespace
            )
        )
        .where(
            _PG_NAMESPACE.c.nspname == schema,
            _PG_CLASS.c.relname.in_(tables),
            _PG_TRIGGER.c.tgisinternal.is_(False),
            _PG_TRIGGER.c.tgtype.op("&")(_TRIGGER_TYPE_DELETE) != 0,
            _PG_TRIGGER.c.tgenabled.in_(("O", "A")),
        )
        .order_by(_PG_CLASS.c.relname, _PG_TRIGGER.c.tgname)
    ).all()
    return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]


def _sqlite_in_transaction(connection: Connection) -> bool:
    raw = getattr(connection.connection, "dbapi_connection", None)
    return bool(getattr(raw, "in_transaction", False))


def lift_delete_guards(connection: Connection, tables: Iterable[str]) -> LiftedGuards:
    """Let the current transaction delete the bound tenant's rows of ``tables`` (see above). The
    caller must restore them with ``restore_delete_guards`` in the same transaction."""
    names = _check_tables(tables)
    if connection.dialect.name == "postgresql":
        schema = _current_schema(connection)
        where = _quote(schema)
        triggers = _pg_delete_triggers(connection, schema, names)
        for name in names:
            _execute_ddl(
                connection,
                f"CREATE POLICY {_quote(CLEAR_POLICY)} ON {where}.{_quote(name)} AS PERMISSIVE "
                "FOR DELETE TO CURRENT_USER USING (agency_id = app_current_agency_id())",
            )
        for name, trigger, _flag in triggers:
            _execute_ddl(
                connection, f"ALTER TABLE {where}.{_quote(name)} DISABLE TRIGGER {_quote(trigger)}"
            )
        return LiftedGuards("postgresql", tuple(names), tuple(triggers))
    if connection.dialect.name != "sqlite":
        raise RuntimeError(f"unsupported database: {connection.dialect.name}")
    if not _sqlite_in_transaction(connection):
        # pysqlite opens a transaction before a DML statement only: a DROP TRIGGER outside one
        # would be committed at once, and a later failure could not put it back.
        raise RuntimeError("the delete guards are lifted only inside an open transaction")
    rows = connection.execute(
        select(_SQLITE_MASTER.c.tbl_name, _SQLITE_MASTER.c.name, _SQLITE_MASTER.c.sql)
        .where(_SQLITE_MASTER.c.type == "trigger", _SQLITE_MASTER.c.tbl_name.in_(names))
        .order_by(_SQLITE_MASTER.c.tbl_name, _SQLITE_MASTER.c.name)
    ).all()
    lifted = [
        (str(t), str(n), str(sql)) for t, n, sql in rows if _SQLITE_DELETE_TRIGGER.match(sql or "")
    ]
    for _table_name, trigger, _sql in lifted:
        _execute_ddl(connection, f"DROP TRIGGER {_quote(trigger)}")
    return LiftedGuards("sqlite", (), tuple(lifted))


def restore_delete_guards(connection: Connection, lifted: LiftedGuards) -> None:
    """Put back what ``lift_delete_guards`` changed, then check it is all back; raises (and the
    caller rolls back) otherwise."""
    if lifted.dialect == "sqlite":
        for _table_name, _trigger, sql in lifted.triggers:
            _execute_ddl(connection, sql)
        present = set(
            connection.scalars(
                select(_SQLITE_MASTER.c.name).where(_SQLITE_MASTER.c.type == "trigger")
            )
        )
        if not {trigger for _t, trigger, _s in lifted.triggers} <= present:
            raise RuntimeError("a delete guard was not restored")
        return
    schema = _current_schema(connection)
    where = _quote(schema)
    for name, trigger, flag in lifted.triggers:
        how = "ENABLE ALWAYS" if flag == "A" else "ENABLE"
        _execute_ddl(
            connection, f"ALTER TABLE {where}.{_quote(name)} {how} TRIGGER {_quote(trigger)}"
        )
    for name in lifted.policy_tables:
        _execute_ddl(connection, f"DROP POLICY {_quote(CLEAR_POLICY)} ON {where}.{_quote(name)}")
    left = connection.scalar(
        select(func.count()).where(
            _PG_POLICIES.c.schemaname == schema, _PG_POLICIES.c.policyname == CLEAR_POLICY
        )
    )
    names = sorted({name for name, _t, _f in lifted.triggers})
    back = _pg_delete_triggers(connection, schema, names) if names else []
    if left or sorted(back) != sorted(lifted.triggers):
        raise RuntimeError("a delete guard was not restored")

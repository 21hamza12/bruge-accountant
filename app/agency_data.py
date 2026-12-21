"""Emptying one agency of its activity: ``python -m app clear-agency-data`` (CLI only, no route).

The pilot agency ran its trials on the live database; the owner chose to start again with the
agency and its accounts kept (December 2026). Every table of the schema is in exactly one group
below, and a test fails on a table in none, so a table added later cannot be forgotten:

* ``KEPT_TABLES``: the agency and its configuration. The agency row (name, slug, currency, the
  direct label, its suspension), its users (logins, roles, passwords, lock counters), the
  Amadeus signs of its staff, its partners with their fees and aliases, its AI settings, its
  printed details (« Coordonnées »), outstanding temporary passwords (they expire within 30
  minutes; a password is never touched), and the owner's payments for the agency.
* ``CLEARED_TABLES``: everything the agency did. Sales and their history, reports and their
  lines, days, exports, comparisons and flags, clients and every movement of their accounts,
  partner movements and closings, the chat and the AI usage, the audit events (except those of
  an earlier clear, kept as the history of clears) and the web sessions of its users (everyone
  signs in again). The invoice, receipt, credit note and client numbers are the highest number
  stored plus one, so they start again at 1 once the rows are gone.
* ``NO_AGENCY_TABLES``: rows of no agency (the platform owner, the sign-in rate limits).

Everything happens in the caller's single transaction, scoped to the bound tenant: on Postgres the
row-level policies, and every statement filters on ``agency_id`` too. The append-only tables
refuse deletes, so their guards are lifted for that transaction only and put back before the
commit (``db_roles.lift_delete_guards``). Uploaded reports and stored exports are database rows:
no file on disk is involved.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import ColumnElement, CursorResult, Table, delete, func, select
from sqlalchemy.orm import Session

from app import audit, db_roles
from app.db import Base
from app.tenancy import set_local_lock_timeout

KEPT_TABLES: frozenset[str] = frozenset(
    {
        "agencies",
        "users",
        "staff_sign_links",
        "temporary_passwords",
        "partners",
        "partner_fees",
        "partner_aliases",
        "agency_ai_settings",
        "agency_details",
        "owner_payments",
    }
)
CLEARED_TABLES: frozenset[str] = frozenset(
    {
        # reports, days, sales
        "uploads",
        "tickets",
        "amadeus_lines",
        "report_days",
        "day_events",
        "day_exports",
        "day_acknowledgements",
        "sales",
        "sale_tickets",
        "sale_versions",
        "comparison_runs",
        "comparison_flags",
        "flag_decisions",
        # partner accounts
        "partner_periods",
        "partner_entries",
        "partner_entry_decisions",
        "partner_payments",
        # clients and their accounts
        "clients",
        "client_merges",
        "client_aliases",
        "client_alias_events",
        "sale_clients",
        "sale_client_events",
        "client_payments",
        "client_payment_choices",
        "client_payment_cancellations",
        "client_refunds",
        "client_account_decisions",
        "client_invoices",
        "client_invoice_lines",
        "client_invoice_sales",
        "client_credit_note_requests",
        "client_credit_note_decisions",
        "client_credit_notes",
        "client_opening_balances",
        "client_opening_balance_decisions",
        "client_opening_balance_cancellations",
        # the chat, the AI, the audit trail, the sessions
        "chat_messages",
        "ai_usage",
        "weekly_advice",
        "audit_events",
        "user_sessions",
    }
)
NO_AGENCY_TABLES: frozenset[str] = frozenset(
    {"platform_owners", "owner_sessions", "owner_payment_cancellations", "rate_limit_buckets"}
)
# Kept, and not counted: under the tenant binding the owner's records are not readable.
OWNER_SIDE_TABLES: frozenset[str] = frozenset({"owner_payments"})
# Audit events a clear never deletes: the history of the clears themselves.
KEPT_AUDIT_EVENTS = (audit.AGENCY_DATA_CLEARED,)
LOCK_TIMEOUT = "10s"  # a busy table makes the clear fail (and roll back), never hang
FIRST = "user_sessions"  # a plain DML first: on SQLite it opens the transaction the guards need
MAX_CLIENT_PASSES = 10  # merged clients point one level up: two passes are enough


class ClearError(RuntimeError):
    """The clear could not finish cleanly; the caller rolls back and nothing is deleted."""


@dataclass(frozen=True)
class Plan:
    delete: dict[str, int]  # cleared table -> rows of the agency it holds
    keep: dict[str, int]  # kept table -> rows of the agency that stay

    @property
    def total(self) -> int:
        return sum(self.delete.values())


def deletion_order() -> list[Table]:
    """The cleared tables, every child before its parent, ``FIRST`` first."""
    order = [t for t in reversed(Base.metadata.sorted_tables) if t.name in CLEARED_TABLES]
    first = next(t for t in order if t.name == FIRST)
    if any(fk.column.table is first for t in order for fk in t.foreign_keys):
        raise ClearError(f"{FIRST} is referenced: it cannot be deleted first")
    return [first, *(t for t in order if t is not first)]


def _scope(table: Table, agency_id: int) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = [table.c.agency_id == agency_id]
    if table.name == "audit_events":
        conditions.append(table.c.event_type.not_in(KEPT_AUDIT_EVENTS))
    return conditions


def _count(db: Session, table: Table, conditions: list[ColumnElement[bool]]) -> int:
    return int(db.scalar(select(func.count()).select_from(table).where(*conditions)) or 0)


def plan(db: Session, agency_id: int) -> Plan:
    """What a clear would delete and keep, per table. The session must be bound to the agency."""
    tables = Base.metadata.tables
    cleared = {
        name: _count(db, tables[name], _scope(tables[name], agency_id))
        for name in sorted(CLEARED_TABLES)
    }
    kept: dict[str, int] = {}
    for name in sorted(KEPT_TABLES - OWNER_SIDE_TABLES):
        table = tables[name]
        column = table.c.id if name == "agencies" else table.c.agency_id
        kept[name] = _count(db, table, [column == agency_id])
    return Plan(cleared, kept)


def _delete(db: Session, table: Table, agency_id: int) -> int:
    conditions = _scope(table, agency_id)
    if table.name != "clients":
        result = cast(CursorResult[Any], db.execute(delete(table).where(*conditions)))
        return int(result.rowcount)
    # A merged client points at the client it was merged into (RESTRICT): the merged ones go first
    # (SQLite checks a RESTRICT key row by row, inside the statement).
    total = 0
    for _ in range(MAX_CLIENT_PASSES):
        still_pointed_at = select(table.c.merged_into_id).where(
            table.c.agency_id == agency_id, table.c.merged_into_id.is_not(None)
        )
        result = cast(
            CursorResult[Any],
            db.execute(delete(table).where(*conditions, table.c.id.not_in(still_pointed_at))),
        )
        if not result.rowcount:
            break
        total += int(result.rowcount)
    if _count(db, table, conditions):
        raise ClearError("some clients could not be deleted")
    return total


def clear(db: Session, agency_id: int) -> dict[str, int]:
    """Delete the activity of the agency the session is bound to, in the current transaction;
    the caller records the audit event and commits (or rolls back on any error). Returns the
    rows deleted per table."""
    order = deletion_order()
    if db.get_bind().dialect.name == "postgresql":
        set_local_lock_timeout(db, LOCK_TIMEOUT)
    deleted = {order[0].name: _delete(db, order[0], agency_id)}
    lifted = db_roles.lift_delete_guards(db.connection(), [t.name for t in order])
    for table in order[1:]:
        deleted[table.name] = _delete(db, table, agency_id)
    db_roles.restore_delete_guards(db.connection(), lifted)
    left = {name: n for name, n in plan(db, agency_id).delete.items() if n}
    if left:
        raise ClearError(f"rows are left in: {', '.join(sorted(left))}")
    return dict(sorted(deleted.items()))

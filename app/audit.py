"""Audit events: who did what, never with a secret.

Every event goes to the ``audit_events`` table (append-only under row-level security) and to the
JSON log (``app.audit`` logger), so an event with no agency (a failed login for an unknown phone,
which no policy lets anyone read back) still shows up where operators can see it.

Rules, enforced by ``_check_details``:

* ``details`` holds ids, counts and short internal reasons. A key that looks like a credential
  (password, token, secret, hash, csrf, cookie) is a programming error and raises.
* ``now`` is the application clock (the injected one in tests); without it the database's own
  default time is used.
* Events an anonymous client can make at will (a failed CSRF check, a rate-limited request) are
  NOT written to the table per request: ``log_only`` sends them to the JSON log, and a rate
  limit writes one row per bucket window (the first rejection). Otherwise a flood of bare POSTs
  would be a flood of inserts.
* Phone numbers are masked with ``mask_phone`` before they get here.
* ``agency_id`` is NULL only when no tenant is known; then ``actor_user_id`` must be NULL too
  (a CHECK constraint says so).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.models import AuditEvent

log = logging.getLogger("app.audit")

LOGIN_SUCCESS = "login_success"
LOGIN_FAILURE = "login_failure"
LOGOUT = "logout"
RATE_LIMITED = "rate_limited"
CSRF_FAILED = "csrf_failed"
PERMISSION_DENIED = "permission_denied"
PASSWORD_CHANGED = "password_changed"  # noqa: S105 - an event name, not a secret
TEMP_PASSWORD_ISSUED = "temp_password_issued"  # noqa: S105 - an event name
USER_CREATED = "user_created"
USER_DEACTIVATED = "user_deactivated"
USER_ROLE_CHANGED = "user_role_changed"
SIGN_LINKED = "staff_sign_linked"
SIGN_UNLINKED = "staff_sign_unlinked"
UPLOAD_SUCCEEDED = "upload_succeeded"
UPLOAD_FAILED = "upload_failed"
PARTNER_CREATED = "partner_created"
PARTNER_UPDATED = "partner_updated"
PARTNER_FEE_SET = "partner_fee_set"
PARTNER_DEACTIVATED = "partner_deactivated"
PARTNER_REACTIVATED = "partner_reactivated"
ALIAS_PROPOSED = "alias_proposed"
ALIAS_APPROVED = "alias_approved"
ALIAS_REJECTED = "alias_rejected"
ALIAS_REACTIVATED = "alias_reactivated"
SALE_CREATED = "sale_created"
SALE_EDITED = "sale_edited"
SALE_VOIDED = "sale_voided"
SALE_MOVED = "sale_moved"
# « Annuler après clôture » (the manager, in one transaction): ids and counts only
SALE_CANCELLED_AFTER_CLOSE = "sale_cancelled_after_close"
DAY_OPENED = "day_opened"
DAY_CLOSED = "day_closed"
DAY_REOPENED = "day_reopened"
DAY_EXPORT_STORED = "day_export_stored"
EXPORT_DOWNLOADED = "export_downloaded"
APRES_COMPARED = "apres_compared"  # the parallel-run comparison (counts only)
COMPARISON_RUN = "comparison_run"
COMPARISON_SUPERSEDED = "comparison_flags_superseded"
DAY_APPROVED = "day_approved"
FLAG_ANSWERED = "flag_answered"
FLAG_VALIDATED = "flag_validated"
FLAG_REJECTED = "flag_rejected"
OVERRIDE_VALIDATED = "override_validated"
PARTNER_LIST_ACKNOWLEDGED = "partner_list_acknowledged"
AI_BUDGET_SET = "ai_budget_set"  # the operator changed an agency's AI budget (the CLI)
# The operator emptied an agency of its activity (clear-agency-data): the operator and the
# number of rows per table only. Kept by any later clear.
AGENCY_DATA_CLEARED = "agency_data_cleared"
AGENCY_BOOTSTRAPPED = "agency_bootstrapped"  # bootstrap-agency (the CLI): agency and manager
AGENCY_DETAILS_SAVED = "agency_details_saved"  # the names of the fields changed, never values
PARTNER_STATEMENT_DOWNLOADED = "partner_statement_downloaded"  # ids and dates only
SALES_REPORT_DOWNLOADED = "sales_report_downloaded"  # the two dates only
# H2: « Ce qu'on nous doit, par ancienneté » or « Encaissements » as Excel: which, and dates only
MONEY_REPORT_DOWNLOADED = "money_report_downloaded"
PARTNER_OPENING_ENTERED = "partner_opening_entered"  # ids and the amount only
PARTNER_REFUND_PROPOSED = "partner_refund_proposed"  # an Amadeus RFND line (F4): ids, amount
# Clients (phase G1): ids, codes and the names of the fields changed, never a name or a phone.
CLIENT_CREATED = "client_created"
CLIENT_EDITED = "client_edited"
CLIENT_MERGED = "client_merged"
CLIENT_SALE_ATTACHED = "client_sale_attached"
CLIENT_SALE_DETACHED = "client_sale_detached"  # « Remettre à vérifier »
CLIENT_NAME_FORGOTTEN = "client_name_forgotten"  # « Oublier » a remembered name
# Client accounts (phase G2): ids, numbers, amounts and dates, never a name, phone or reason.
CLIENT_PAYMENT_RECORDED = "client_payment_recorded"
CLIENT_CHOICE_WITHDRAWN = "client_payment_choice_withdrawn"
CLIENT_REFUND_ENTERED = "client_refund_entered"
CLIENT_CANCELLATION_ENTERED = "client_payment_cancellation_entered"
CLIENT_ACCOUNT_DECIDED = "client_account_decided"
# Client invoices (phase G3): ids, numbers, amounts and dates, never a name, phone or reason.
CLIENT_INVOICE_ISSUED = "client_invoice_issued"
CLIENT_CREDIT_NOTE_REQUESTED = "client_credit_note_requested"
CLIENT_CREDIT_NOTE_DECIDED = "client_credit_note_decided"
CLIENT_CREDIT_NOTE_ISSUED = "client_credit_note_issued"
# Client documents (phase G4): which one, the client's id and the dates, never a name.
CLIENT_REPORT_DOWNLOADED = "client_report_downloaded"
# Client opening balances (phase G6): ids, amounts and dates, never a name, a note or a reason.
CLIENT_OPENING_ENTERED = "client_opening_balance_entered"
CLIENT_OPENING_DECIDED = "client_opening_balance_decided"
CLIENT_OPENING_CANCELLED = "client_opening_balance_cancelled"
# The platform owner (phase I). Written with no agency (no tenant can read them back) and to the
# JSON log: ids, amounts, dates and short reasons, never a phone in clear, a name or a password.
OWNER_CREATED = "owner_created"  # the create-owner command
OWNER_LOGIN_SUCCESS = "owner_login_success"
OWNER_LOGIN_FAILURE = "owner_login_failure"
OWNER_LOGOUT = "owner_logout"
OWNER_PASSWORD_CHANGED = "owner_password_changed"  # noqa: S105 - an event name
OWNER_PASSWORD_RESET = "owner_password_reset"  # noqa: S105 - the reset-owner-password command
OWNER_UNLOCKED = "owner_unlocked"  # the unlock-owner command
OWNER_AGENCY_CREATED = "owner_agency_created"
OWNER_AGENCY_SUSPENDED = "owner_agency_suspended"
OWNER_AGENCY_REACTIVATED = "owner_agency_reactivated"
OWNER_MANAGER_PASSWORD_ISSUED = "owner_manager_temp_password_issued"  # noqa: S105 - an event name
OWNER_PAYMENT_RECORDED = "owner_payment_recorded"
OWNER_PAYMENT_CANCELLED = "owner_payment_cancelled"

_SECRET_KEY = re.compile(r"password|passwd|token|secret|hash|csrf|cookie|credential", re.IGNORECASE)


def _check_details(details: dict[str, Any]) -> None:
    for key in details:
        if _SECRET_KEY.search(key):
            raise ValueError(f"audit details must not carry secrets (key {key!r})")


def _log(
    event_type: str,
    agency_id: int | None,
    actor_user_id: int | None,
    ip: str | None,
    data: dict[str, Any],
) -> None:
    log.info(
        "audit",
        extra={
            "event_type": event_type,
            "agency_id": agency_id,
            "actor_user_id": actor_user_id,
            "ip": ip,
            "details": data,
        },
    )


def log_only(
    event_type: str,
    *,
    agency_id: int | None = None,
    actor_user_id: int | None = None,
    ip: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """The JSON log line of an audit event, with no database write."""
    data = dict(details or {})
    _check_details(data)
    _log(event_type, agency_id, actor_user_id, ip, data)


def record(
    db: Session,
    event_type: str,
    *,
    agency_id: int | None = None,
    actor_user_id: int | None = None,
    ip: str | None = None,
    details: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> None:
    """Add one event to the current transaction (and log it). The caller commits."""
    data = dict(details or {})
    _check_details(data)
    event = AuditEvent(
        agency_id=agency_id,
        actor_user_id=actor_user_id,
        event_type=event_type,
        ip=ip,
        details=data,
    )
    if now is not None:
        event.created_at = now
    db.add(event)
    db.flush()
    _log(event_type, agency_id, actor_user_id, ip, data)


def refused(
    db: Session,
    action: str,
    *,
    agency_id: int,
    actor_user_id: int,
    ip: str | None = None,
    now: datetime | None = None,
) -> None:
    """A ``permission_denied`` event for a service call the actor was not allowed to make. Nothing
    but the action name is recorded (no name, phone or amount). It commits at once, like the web
    guard does: the caller is about to raise, and nothing else was written yet. Every service
    must therefore refuse before its first write (tests pin this for create, edit, void, move,
    close and reopen)."""
    record_and_commit(
        db,
        PERMISSION_DENIED,
        agency_id=agency_id,
        actor_user_id=actor_user_id,
        ip=ip,
        details={"action": action},
        now=now,
    )


def record_and_commit(
    db: Session,
    event_type: str,
    *,
    agency_id: int | None = None,
    actor_user_id: int | None = None,
    ip: str | None = None,
    details: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> None:
    """``record`` and commit at once: for events written just before the request is refused
    (the request's own transaction would be rolled back by the error)."""
    record(
        db,
        event_type,
        agency_id=agency_id,
        actor_user_id=actor_user_id,
        ip=ip,
        details=details,
        now=now,
    )
    db.commit()

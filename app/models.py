"""SQLAlchemy models. Every business row carries ``agency_id`` (multi-tenant).

There are deliberately no selling-price columns: prices arrive in Phase 3 as an
append-only history table, and ``price_status`` is never touched by imports.

Tenant safety is enforced by the schema as well as the queries: tickets reference
uploads through composite ``(agency_id, upload_id)`` foreign keys, so a ticket can never
point at another agency's upload.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ColumnElement,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    and_,
    column,
    event,
    extract,
    false,
    func,
    inspect,
    or_,
    true,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.functions import FunctionElement

from app.db import Base, BigIntType, JSONType, UTCDateTime

PRICE_STATUS_AWAITING = "awaiting_price"
MAX_DIRECT_LABEL = 20  # agencies.direct_label (migration 0027)
PHONE_E164_CHECK = (
    "substr(phone, 1, 1) = '+' AND length(phone) BETWEEN 9 AND 16 "
    "AND substr(phone, 2, 1) <> '0' AND rtrim(substr(phone, 2), '0123456789') = ''"
)


def _now() -> datetime:
    return datetime.now(UTC)


class Agency(Base):
    __tablename__ = "agencies"
    # Migration 0004. The slug_lookup policy compares with a setting that reads '' on a reused
    # connection, so an empty slug must never exist.
    __table_args__ = (CheckConstraint("slug <> ''", name="slug_nonempty"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    currency: Mapped[str] = mapped_column(String(3), default="MRU")
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    # Migration 0026 (phase I): set by the platform owner; NULL means active. A suspended
    # agency's users cannot sign in and their sessions stop resolving (app.auth).
    suspended_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Migration 0027: what a direct sale is called (the AG column, « Vente directe … », the
    # recognition of a pasted booking). Set by the platform owner when adding the agency; NULL
    # means ``AG_LABEL_DIRECT`` (the pilot agency, and every agency added before 0027).
    direct_label: Mapped[str | None] = mapped_column(String(MAX_DIRECT_LABEL))

    @property
    def is_suspended(self) -> bool:
        return self.suspended_at is not None

    @property
    def sale_label(self) -> str:
        """The direct-sale label of this agency (``direct_label``, else ``AG_LABEL_DIRECT``)."""
        return self.direct_label or AG_LABEL_DIRECT


class Upload(Base):
    __tablename__ = "uploads"
    __table_args__ = (
        # Target of the tickets' composite foreign keys.
        UniqueConstraint("agency_id", "id", name="uq_uploads_agency_id_id"),
        CheckConstraint("ticket_count >= 0", name="ticket_count_nonneg"),
        # A NULL count (not recorded yet) passes these checks; only a negative number fails.
        CheckConstraint("inserted_count >= 0", name="inserted_count_nonneg"),
        CheckConstraint("updated_count >= 0", name="updated_count_nonneg"),
        ForeignKeyConstraint(
            ["agency_id", "uploaded_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_uploads_agency_uploaded_by_user",
            ondelete="RESTRICT",
        ),
        Index("ix_uploads_agency_sha256", "agency_id", "sha256"),
        Index("ix_uploads_agency_report_date", "agency_id", "report_date"),
        Index("ix_uploads_agency_uploaded_by", "agency_id", "uploaded_by_user_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    filename: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64))
    report_range_raw: Mapped[str] = mapped_column(String(32))
    report_date: Mapped[date] = mapped_column(Date)
    generated_on: Mapped[date] = mapped_column(Date)
    ticket_count: Mapped[int]
    warnings: Mapped[list[str]] = mapped_column(JSONType)
    uploaded_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    # Added by migration 0002; import_report records them (the uploader once there are logins).
    inserted_count: Mapped[int | None] = mapped_column(Integer)
    updated_count: Mapped[int | None] = mapped_column(Integer)
    uploaded_by_user_id: Mapped[int | None] = mapped_column(BigIntType)


class Ticket(Base):
    __tablename__ = "tickets"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "first_upload_id"],
            ["uploads.agency_id", "uploads.id"],
            name="fk_tickets_agency_first_upload",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "last_upload_id"],
            ["uploads.agency_id", "uploads.id"],
            name="fk_tickets_agency_last_upload",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("agency_id", "ticket_no", name="uq_tickets_agency_ticket_no"),
        # Named so Phase 3 can replace it with the full list of statuses.
        CheckConstraint("price_status IN ('awaiting_price')", name="price_status"),
        CheckConstraint("pax_type IN ('ADT', 'CHD', 'INF')", name="pax_type"),
        Index("ix_tickets_agency_report_date_staff", "agency_id", "report_date", "staff_sign"),
        Index("ix_tickets_agency_booking_ref", "agency_id", "booking_ref"),
        Index("ix_tickets_agency_first_upload", "agency_id", "first_upload_id"),
        Index("ix_tickets_agency_last_upload", "agency_id", "last_upload_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    first_upload_id: Mapped[int] = mapped_column(BigIntType)
    last_upload_id: Mapped[int] = mapped_column(BigIntType)
    report_date: Mapped[date] = mapped_column(Date)
    ticket_no: Mapped[str] = mapped_column(String(32))
    seq_no: Mapped[str] = mapped_column(String(32))
    airline: Mapped[str] = mapped_column(String(8))
    cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    passenger_name: Mapped[str] = mapped_column(Text)
    pax_type: Mapped[str] = mapped_column(String(3))
    staff_sign: Mapped[str] = mapped_column(String(32))
    transaction_type: Mapped[str] = mapped_column(String(16))
    booking_ref: Mapped[str] = mapped_column(String(16))
    flags: Mapped[list[str]] = mapped_column(JSONType)
    price_status: Mapped[str] = mapped_column(String(32), default=PRICE_STATUS_AWAITING)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, server_default=func.now()
    )


class AmadeusLine(Base):
    """One parsed line of one upload of an Amadeus report: the original report, as received.

    Append-only (migration 0006: no UPDATE/DELETE policy on Postgres, triggers on SQLite). Unlike
    ``tickets`` it is never overwritten by a later upload, so the lines of an upload can be read
    back in file order (``seq_order``). A re-upload of identical bytes for the same day stores no
    second set; ``repository.lines_upload_for`` names the upload that holds the lines.
    """

    __tablename__ = "amadeus_lines"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "upload_id"],
            ["uploads.agency_id", "uploads.id"],
            name="fk_amadeus_lines_agency_upload",
            ondelete="RESTRICT",
        ),
        # The parser keeps the first line of a repeated DOC NUMBER: a valid parse never hits this.
        UniqueConstraint(
            "agency_id", "upload_id", "doc_number", name="uq_amadeus_lines_agency_upload_doc"
        ),
        CheckConstraint("pax_type IN ('ADT', 'CHD', 'INF')", name="pax_type"),
        CheckConstraint("seq_order >= 1", name="seq_order_positive"),
        CheckConstraint("source_row >= 1", name="source_row_positive"),
        CheckConstraint("doc_number <> ''", name="doc_number_nonempty"),
        Index("ix_amadeus_lines_agency_upload_order", "agency_id", "upload_id", "seq_order"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    upload_id: Mapped[int] = mapped_column(BigIntType)
    seq_no: Mapped[str] = mapped_column(String(32))
    seq_order: Mapped[int] = mapped_column(Integer)
    doc_number: Mapped[str] = mapped_column(String(32))
    airline: Mapped[str] = mapped_column(String(8))
    total_doc: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    tax: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    comm: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    pax_name: Mapped[str] = mapped_column(Text)
    pax_type: Mapped[str] = mapped_column(String(3))
    staff_sign: Mapped[str] = mapped_column(String(32))
    rloc: Mapped[str] = mapped_column(String(16))
    trnc: Mapped[str] = mapped_column(String(16))
    form_of_payment: Mapped[str | None] = mapped_column(String(16))
    confirmed: Mapped[str | None] = mapped_column(String(32))
    flags: Mapped[list[str]] = mapped_column(JSONType)
    source_row: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


ROLE_MANAGER = "manager"
ROLE_ACCOUNTANT = "accountant"
ROLE_STAFF = "staff"


class User(Base):
    """A login. The phone (E.164) is unique across the whole platform (login has no agency)."""

    __tablename__ = "users"
    __table_args__ = (
        # Target of the composite foreign keys of every table that points at a user.
        UniqueConstraint("agency_id", "id", name="uq_users_agency_id_id"),
        UniqueConstraint("phone", name="uq_users_phone"),
        CheckConstraint("role IN ('manager', 'accountant', 'staff')", name="role"),
        # E.164: "+", then 8 to 15 digits, the first not 0. One expression for both engines: a
        # regex (Postgres ``~``) or GLOB (SQLite) would need two spellings. ``rtrim`` with a
        # character set exists in both, and is empty only when every character is a digit.
        CheckConstraint(PHONE_E164_CHECK, name="phone_e164"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    phone: Mapped[str] = mapped_column(String(20))
    role: Mapped[str] = mapped_column(String(16))
    password_hash: Mapped[str | None] = mapped_column(String(255))
    # Added by migration 0003; what the manager typed when creating the account.
    display_name: Mapped[str | None] = mapped_column(Text)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, server_default=func.now()
    )


class StaffSignLink(Base):
    """Which Amadeus staff sign (``tickets.staff_sign``) belongs to which user."""

    __tablename__ = "staff_sign_links"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "user_id"],
            ["users.agency_id", "users.id"],
            name="fk_staff_sign_links_agency_user",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("agency_id", "staff_sign", name="uq_staff_sign_links_agency_staff_sign"),
        CheckConstraint("length(staff_sign) BETWEEN 2 AND 32", name="staff_sign_length"),
        Index("ix_staff_sign_links_agency_user", "agency_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    user_id: Mapped[int] = mapped_column(BigIntType)
    staff_sign: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


class UserSession(Base):
    """A server-side session; only the sha256 of the cookie token is stored."""

    __tablename__ = "user_sessions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "user_id"],
            ["users.agency_id", "users.id"],
            name="fk_user_sessions_agency_user",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("token_hash", name="uq_user_sessions_token_hash"),
        CheckConstraint("length(token_hash) = 64", name="token_hash_length"),
        Index("ix_user_sessions_agency_user", "agency_id", "user_id"),
        Index("ix_user_sessions_absolute_expires_at", "absolute_expires_at"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    user_id: Mapped[int] = mapped_column(BigIntType)
    token_hash: Mapped[str] = mapped_column(String(64))
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    idle_expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    absolute_expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class TemporaryPassword(Base):
    """A manager-issued, single-use, short-lived password (only its Argon2 hash is stored)."""

    __tablename__ = "temporary_passwords"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "user_id"],
            ["users.agency_id", "users.id"],
            name="fk_temporary_passwords_agency_user",
            ondelete="RESTRICT",
        ),
        Index("ix_temporary_passwords_agency_user", "agency_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    user_id: Mapped[int] = mapped_column(BigIntType)
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class AuditEvent(Base):
    """Security-relevant events. ``agency_id`` is NULL for events before a tenant is known."""

    __tablename__ = "audit_events"
    __table_args__ = (
        # Both columns are nullable: the key is only enforced once an agency and actor are set.
        ForeignKeyConstraint(
            ["agency_id", "actor_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_audit_events_agency_actor",
            ondelete="RESTRICT",
        ),
        # Without an agency the foreign key above is not enforced (a NULL column skips it), so an
        # unscoped row could name any user as its actor. Only a row with an agency has an actor.
        CheckConstraint("agency_id IS NOT NULL OR actor_user_id IS NULL", name="actor_has_agency"),
        Index("ix_audit_events_agency_created_at", "agency_id", "created_at"),
        Index("ix_audit_events_created_at", "created_at"),
        # A row without an agency is never readable (row-level security, migration 0003), and
        # INSERT ... RETURNING needs SELECT on the new row. Without RETURNING, SQLAlchemy takes
        # the id from the sequence first, so the ORM can still write such a row.
        {"implicit_returning": False},
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int | None] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    actor_user_id: Mapped[int | None] = mapped_column(BigIntType)
    event_type: Mapped[str] = mapped_column(String(64))
    ip: Mapped[str | None] = mapped_column(String(45))
    details: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


class RateLimitBucket(Base):
    """Fixed-window counters shared by every instance. Not agency-scoped (keys hold no tenant)."""

    __tablename__ = "rate_limit_buckets"
    __table_args__ = (
        CheckConstraint("count >= 0", name="count_nonneg"),
        Index("ix_rate_limit_buckets_window_start", "window_start"),
        # Migration 0004: every login attempt updates a row, so keep room for HOT updates.
        {"postgresql_with": {"fillfactor": 70}},
    )

    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(UTCDateTime, primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class Partner(Base):
    """A partner agency that buys tickets from this agency (AG = its name in the Amadeus report).

    ``name_key`` is the name casefolded with whitespace collapsed: unique per agency, and never
    ``bruge``, which means a direct sale. Deactivating keeps the row and its fee history.
    """

    __tablename__ = "partners"
    __table_args__ = (
        UniqueConstraint("agency_id", "id", name="uq_partners_agency_id_id"),
        UniqueConstraint("agency_id", "name_key", name="uq_partners_agency_name_key"),
        CheckConstraint("name_key <> 'bruge'", name="name_key_not_bruge"),
        CheckConstraint("name_key <> ''", name="name_key_nonempty"),
        # Same E.164 rule as users.phone; a partner may have no phone.
        CheckConstraint(f"phone IS NULL OR ({PHONE_E164_CHECK})", name="phone_e164"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(120))
    name_key: Mapped[str] = mapped_column(String(480))
    phone: Mapped[str | None] = mapped_column(String(20))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, server_default=func.now()
    )


class PartnerFee(Base):
    """One entry of a partner's fee history. Append-only: a change of fee is a new row, and the
    fee valid on a day is the row with the largest ``valid_from`` on or before it (ties: the
    latest ``created_at``, then the highest id)."""

    __tablename__ = "partner_fees"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "partner_id"],
            ["partners.agency_id", "partners.id"],
            name="fk_partner_fees_agency_partner",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "set_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_partner_fees_agency_set_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint("fee >= 0", name="fee_nonneg"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    partner_id: Mapped[int] = mapped_column(BigIntType)
    fee: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    valid_from: Mapped[date] = mapped_column(Date)
    set_by_user_id: Mapped[int] = mapped_column(BigIntType)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


# The fee lookup: the newest entry of one partner on or before a day (migration 0007).
Index(
    "ix_partner_fees_lookup",
    PartnerFee.agency_id,
    PartnerFee.partner_id,
    PartnerFee.valid_from.desc(),
    PartnerFee.created_at.desc(),
    PartnerFee.id.desc(),
)


# --- Phase B4: report days and sales (migration 0008) ----------------------------------------

DAY_OPEN = "open"
DAY_COMPARED = "compared"
DAY_APPROVED = "approved"
DAY_CLOSED = "closed"
DAY_STATUSES = (DAY_OPEN, DAY_COMPARED, DAY_APPROVED, DAY_CLOSED)
DAY_EVENT_KINDS = ("open", "close", "reopen", "compare", "approve")
SALE_ACTIVE = "active"
SALE_VOIDED = "voided"
AG_DIRECT = "direct"
AG_PARTNER = "partner"
AG_LABEL_DIRECT = "BRUGE"  # the direct-sale label of an agency whose direct_label is NULL
PAYMENT_METHODS = ("cash", "bankily", "masrvi", "sedad", "virement", "cheque", "credit")
SALE_SOURCES = ("form", "paste", "screenshot", "comparison")
TICKET_TYPES = ("TKTT", "EMDA", "EMDS", "RFND", "CANX")
PAX_TYPES = ("ADT", "CHD", "INF")
MIN_REASON_LENGTH = 5


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


# Same E.164 rule as users.phone, on the ``ap`` column.
AP_E164_CHECK = PHONE_E164_CHECK.replace("phone", "ap")
DOC_NUMBER_CHECK = "length(doc_number) = 10 AND rtrim(doc_number, '0123456789') = ''"
REASON_CHECK = f"reason IS NULL OR length(trim(reason)) >= {MIN_REASON_LENGTH}"


class ReportDay(Base):
    """One day of one agency: ``open`` -> ``compared`` -> ``approved`` -> ``closed``.

    Mutable (status, upload compared, closing stamp); every change of status is also a row of the
    append-only ``day_events``. B4 only opens, closes and reopens; the comparison (B8) and the
    approvals (B9) use the other statuses.
    """

    __tablename__ = "report_days"
    __table_args__ = (
        UniqueConstraint("agency_id", "id", name="uq_report_days_agency_id_id"),
        UniqueConstraint("agency_id", "day", name="uq_report_days_agency_day"),
        ForeignKeyConstraint(
            ["agency_id", "compared_upload_id"],
            ["uploads.agency_id", "uploads.id"],
            name="fk_report_days_agency_compared_upload",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "closed_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_report_days_agency_closed_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in_list("status", DAY_STATUSES), name="status"),
        CheckConstraint(
            "status <> 'closed' OR (closed_at IS NOT NULL AND closed_by_user_id IS NOT NULL)",
            name="closed_is_stamped",
        ),
        # The foreign key's column: finding the days an upload was compared on.
        Index("ix_report_days_agency_compared_upload", "agency_id", "compared_upload_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    day: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(16), default=DAY_OPEN)
    compared_upload_id: Mapped[int | None] = mapped_column(BigIntType)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    closed_by_user_id: Mapped[int | None] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, server_default=func.now()
    )


class DayEvent(Base):
    """Append-only: one row per change of status of a report day (who, when, why)."""

    __tablename__ = "day_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "report_day_id"],
            ["report_days.agency_id", "report_days.id"],
            name="fk_day_events_agency_report_day",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "actor_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_day_events_agency_actor",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in_list("kind", DAY_EVENT_KINDS), name="kind"),
        CheckConstraint(_in_list("to_status", DAY_STATUSES), name="to_status"),
        CheckConstraint(
            "from_status IS NULL OR " + _in_list("from_status", DAY_STATUSES), name="from_status"
        ),
        CheckConstraint(
            "kind <> 'reopen' OR (reason IS NOT NULL AND "
            f"length(trim(reason)) >= {MIN_REASON_LENGTH})",
            name="reopen_has_reason",
        ),
        Index("ix_day_events_agency_report_day", "agency_id", "report_day_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    report_day_id: Mapped[int] = mapped_column(BigIntType)
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(16))
    actor_user_id: Mapped[int] = mapped_column(BigIntType)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


class Sale(Base):
    """The head of a sale: one or more tickets sold with ONE price (P.B), AG, CLT, AP, payment.

    Written only by ``app/sales.py``. The content lives in the append-only ``sale_versions``;
    ``current_version`` says which one is current. The row never moves to another agency; it
    can move to another day (``sales.move_sale_day``, a ticket found in a later report), and the
    move is a new version like any other change.
    """

    __tablename__ = "sales"
    __table_args__ = (
        UniqueConstraint("agency_id", "id", name="uq_sales_agency_id_id"),
        ForeignKeyConstraint(
            ["agency_id", "report_day_id"],
            ["report_days.agency_id", "report_days.id"],
            name="fk_sales_agency_report_day",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "created_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_sales_agency_created_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint("current_version >= 1", name="current_version_positive"),
        CheckConstraint(_in_list("status", (SALE_ACTIVE, SALE_VOIDED)), name="status"),
        CheckConstraint("length(staff_sign) BETWEEN 2 AND 32", name="staff_sign_length"),
        Index("ix_sales_agency_day_sign", "agency_id", "report_day_id", "staff_sign"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    report_day_id: Mapped[int] = mapped_column(BigIntType)
    staff_sign: Mapped[str] = mapped_column(String(32))
    created_by_user_id: Mapped[int] = mapped_column(BigIntType)
    current_version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(16), default=SALE_ACTIVE)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, server_default=func.now()
    )


class SaleTicket(Base):
    """The tickets a sale holds now. ``UNIQUE (agency_id, doc_number)`` is the duplicate guard: a
    ticket number is in at most one sale per agency, even when two requests race.

    A ticket removed from a sale (or the tickets of a voided sale) has its row DELETED, which
    frees the number; what was there stays in the sale's versions. Only ``app/sales.py`` writes.
    """

    __tablename__ = "sale_tickets"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "sale_id"],
            ["sales.agency_id", "sales.id"],
            name="fk_sale_tickets_agency_sale",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("agency_id", "doc_number", name="uq_sale_tickets_agency_doc_number"),
        UniqueConstraint(
            "agency_id", "sale_id", "position", name="uq_sale_tickets_agency_sale_position"
        ),
        CheckConstraint(DOC_NUMBER_CHECK, name="doc_number_format"),
        CheckConstraint("position >= 1", name="position_positive"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    sale_id: Mapped[int] = mapped_column(BigIntType)
    doc_number: Mapped[str] = mapped_column(String(15))
    position: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


class SaleVersion(Base):
    """Append-only: a full snapshot of a sale at one version (including its tickets). The first
    row is the creation; every edit and the void add one; no row ever changes."""

    __tablename__ = "sale_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "sale_id"],
            ["sales.agency_id", "sales.id"],
            name="fk_sale_versions_agency_sale",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "report_day_id"],
            ["report_days.agency_id", "report_days.id"],
            name="fk_sale_versions_agency_report_day",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "partner_id"],
            ["partners.agency_id", "partners.id"],
            name="fk_sale_versions_agency_partner",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "actor_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_sale_versions_agency_actor",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "agency_id", "sale_id", "version_no", name="uq_sale_versions_agency_sale_version"
        ),
        CheckConstraint("version_no >= 1", name="version_no_positive"),
        CheckConstraint(_in_list("ag_kind", (AG_DIRECT, AG_PARTNER)), name="ag_kind"),
        CheckConstraint(
            "(ag_kind = 'partner') = (partner_id IS NOT NULL)", name="partner_iff_partner_sale"
        ),
        CheckConstraint(
            "ag_kind <> 'partner' OR fee_applied IS NOT NULL", name="partner_sale_has_fee"
        ),
        CheckConstraint(
            "ag_kind <> 'direct' OR (clt IS NOT NULL AND length(trim(clt)) >= 1)",
            name="direct_sale_has_client",
        ),
        CheckConstraint("pb >= 0", name="pb_nonneg"),
        CheckConstraint("cost_total >= 0", name="cost_total_nonneg"),
        CheckConstraint("fee_applied IS NULL OR fee_applied >= 0", name="fee_applied_nonneg"),
        CheckConstraint(
            "fee_override_reason IS NULL OR length(trim(fee_override_reason)) >= "
            f"{MIN_REASON_LENGTH}",
            name="fee_override_reason_length",
        ),
        CheckConstraint(f"ap IS NULL OR ({AP_E164_CHECK})", name="ap_e164"),
        CheckConstraint("NOT client_refused_phone OR ap IS NULL", name="refused_phone_has_no_ap"),
        CheckConstraint(_in_list("payment_method", PAYMENT_METHODS), name="payment_method"),
        CheckConstraint(_in_list("source", SALE_SOURCES), name="source"),
        CheckConstraint(REASON_CHECK, name="reason_length"),
        CheckConstraint("length(staff_sign) BETWEEN 2 AND 32", name="staff_sign_length"),
        # The foreign key's column: a partner's sales (statements, invoices).
        Index("ix_sale_versions_agency_partner", "agency_id", "partner_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    sale_id: Mapped[int] = mapped_column(BigIntType)
    version_no: Mapped[int] = mapped_column(Integer)
    report_day_id: Mapped[int] = mapped_column(BigIntType)
    staff_sign: Mapped[str] = mapped_column(String(32))
    ag_kind: Mapped[str] = mapped_column(String(8))
    partner_id: Mapped[int | None] = mapped_column(BigIntType)
    ag_label: Mapped[str] = mapped_column(String(120))
    # The fee row used is informational (no foreign key: partner_fees has no (agency_id, id) key
    # to reference, and the amount applied is stored right here).
    partner_fee_id: Mapped[int | None] = mapped_column(BigIntType)
    fee_applied: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    fee_override_reason: Mapped[str | None] = mapped_column(Text)
    # A short hash of what a validator approves on a one-off fee (partner, fee, reason and the
    # tickets with their costs); NULL for a version without an override and for versions written
    # before migration 0013. ``sales_rules.override_digest`` makes it.
    override_digest: Mapped[str | None] = mapped_column(String(16))
    pb: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    cost_total: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    clt: Mapped[str | None] = mapped_column(Text)
    ap: Mapped[str | None] = mapped_column(String(20))
    client_refused_phone: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    payment_method: Mapped[str] = mapped_column(String(16))
    tickets: Mapped[list[dict[str, Any]]] = mapped_column(JSONType)
    voided: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    source: Mapped[str] = mapped_column(String(16))
    actor_user_id: Mapped[int] = mapped_column(BigIntType)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


# --- Phase B6: partner aliases (migration 0010) ---------------------------------------------

ALIAS_PENDING = "pending"
ALIAS_APPROVED = "approved"
ALIAS_REJECTED = "rejected"
ALIAS_STATUSES = (ALIAS_PENDING, ALIAS_APPROVED, ALIAS_REJECTED)


class PartnerAlias(Base):
    """Another name an agency is known by in the Amadeus text (``AP``), for one partner. An agent
    proposes it (``pending``), a manager or accountant approves it (it then matches like the
    partner's own name) or rejects it (never proposed again). The partner's own name is an
    implicit alias and is not stored. Rows are never deleted. ``alias_key`` is unique per agency
    (``app.parsing.pnr_sales.normalise_key``)."""

    __tablename__ = "partner_aliases"
    __table_args__ = (
        UniqueConstraint("agency_id", "alias_key", name="uq_partner_aliases_agency_alias_key"),
        ForeignKeyConstraint(
            ["agency_id", "partner_id"],
            ["partners.agency_id", "partners.id"],
            name="fk_partner_aliases_agency_partner",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "proposed_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_partner_aliases_agency_proposed_by",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "decided_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_partner_aliases_agency_decided_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in_list("status", ALIAS_STATUSES), name="status"),
        CheckConstraint("alias_key <> ''", name="alias_key_nonempty"),
        CheckConstraint(
            "(status = 'pending' AND decided_at IS NULL AND decided_by_user_id IS NULL) OR "
            "(status <> 'pending' AND decided_at IS NOT NULL AND decided_by_user_id IS NOT NULL)",
            name="decision_consistent",
        ),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    partner_id: Mapped[int] = mapped_column(BigIntType)
    alias: Mapped[str] = mapped_column(String(120))
    alias_key: Mapped[str] = mapped_column(String(480))
    status: Mapped[str] = mapped_column(String(16), default=ALIAS_PENDING, server_default="pending")
    proposed_by_user_id: Mapped[int] = mapped_column(BigIntType)
    decided_by_user_id: Mapped[int | None] = mapped_column(BigIntType)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


Index("ix_partner_aliases_agency_status", PartnerAlias.agency_id, PartnerAlias.status)


# --- Phase B8: the comparison with the Amadeus report (migration 0011) ---------------------------

FLAG_DIFFERENT = "different"
FLAG_NOT_SENT = "not_sent"
FLAG_NOT_IN_AMADEUS = "not_in_amadeus"
FLAG_ELSEWHERE = "elsewhere"
FLAG_BAD_NUMBER = "bad_number"
FLAG_KINDS = (FLAG_DIFFERENT, FLAG_NOT_SENT, FLAG_NOT_IN_AMADEUS, FLAG_ELSEWHERE, FLAG_BAD_NUMBER)
FLAG_FIELDS = ("airline", "total_doc", "pax_name", "pax_type", "staff_sign", "rloc", "trnc")
FLAG_FIELD_DOC_NUMBER = "doc_number"
FLAG_OPEN = "open"
FLAG_ANSWERED = "answered"
FLAG_RESOLVED = "resolved"
FLAG_SUPERSEDED = "superseded"
FLAG_MOVED = "moved"
FLAG_STATUSES = (FLAG_OPEN, FLAG_ANSWERED, FLAG_RESOLVED, FLAG_SUPERSEDED, FLAG_MOVED)
# A flag in one of these statuses is "live": the one flag of its key for the day. The partial
# unique index (Postgres, migration 0011) and ``app/flags.py`` (SQLite) allow one per key.
FLAG_LIVE_STATUSES = (FLAG_OPEN, FLAG_ANSWERED, FLAG_RESOLVED)
FLAG_KEY_CHECK = f"(kind IN ('{FLAG_DIFFERENT}', '{FLAG_BAD_NUMBER}')) = (field IS NOT NULL)"


class ComparisonRun(Base):
    """Append-only: one run of the comparison of a day with the line set of an upload. Holds the
    counts of the run; who started it (NULL: the system); nothing else changes after the insert."""

    __tablename__ = "comparison_runs"
    __table_args__ = (
        UniqueConstraint("agency_id", "id", name="uq_comparison_runs_agency_id_id"),
        ForeignKeyConstraint(
            ["agency_id", "report_day_id"],
            ["report_days.agency_id", "report_days.id"],
            name="fk_comparison_runs_agency_report_day",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "upload_id"],
            ["uploads.agency_id", "uploads.id"],
            name="fk_comparison_runs_agency_upload",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "started_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_comparison_runs_agency_started_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "matched_count >= 0 AND flag_count >= 0 AND blocking_count >= 0 "
            "AND cancelled_count >= 0 AND move_count >= 0 AND partner_missing_count >= 0",
            name="counts_nonneg",
        ),
        CheckConstraint("blocking_count <= flag_count", name="blocking_within_flags"),
        Index("ix_comparison_runs_agency_day", "agency_id", "report_day_id", "id"),
        Index("ix_comparison_runs_agency_upload", "agency_id", "upload_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    report_day_id: Mapped[int] = mapped_column(BigIntType)
    upload_id: Mapped[int] = mapped_column(BigIntType)
    started_by_user_id: Mapped[int | None] = mapped_column(BigIntType)
    matched_count: Mapped[int] = mapped_column(Integer)
    flag_count: Mapped[int] = mapped_column(Integer)
    blocking_count: Mapped[int] = mapped_column(Integer)
    cancelled_count: Mapped[int] = mapped_column(Integer)
    move_count: Mapped[int] = mapped_column(Integer)
    partner_missing_count: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


class ComparisonFlag(Base):
    """A thing to settle after a comparison. Never deleted; only its status (and the facts that
    follow the ticket: sale, report line, responsible sign) change, and only through
    ``app/flags.py``. On Postgres a partial unique index (migration 0011) keeps one live flag per
    ``(day, ticket number, kind, field)``; on SQLite the service keeps that rule (the index uses an
    expression, which the SQLite reflection tests would warn about)."""

    __tablename__ = "comparison_flags"
    __table_args__ = (
        UniqueConstraint("agency_id", "id", name="uq_comparison_flags_agency_id_id"),
        ForeignKeyConstraint(
            ["agency_id", "report_day_id"],
            ["report_days.agency_id", "report_days.id"],
            name="fk_comparison_flags_agency_report_day",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "run_id"],
            ["comparison_runs.agency_id", "comparison_runs.id"],
            name="fk_comparison_flags_agency_run",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "sale_id"],
            ["sales.agency_id", "sales.id"],
            name="fk_comparison_flags_agency_sale",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in_list("kind", FLAG_KINDS), name="kind"),
        CheckConstraint(
            "field IS NULL OR " + _in_list("field", (*FLAG_FIELDS, FLAG_FIELD_DOC_NUMBER)),
            name="field",
        ),
        CheckConstraint(FLAG_KEY_CHECK, name="field_iff_different_or_bad_number"),
        CheckConstraint(_in_list("status", FLAG_STATUSES), name="status"),
        Index("ix_comparison_flags_agency_day_status", "agency_id", "report_day_id", "status"),
        Index("ix_comparison_flags_agency_sign_status", "agency_id", "responsible_sign", "status"),
        Index("ix_comparison_flags_agency_status_blocking", "agency_id", "status", "blocking"),
        Index("ix_comparison_flags_agency_run", "agency_id", "run_id"),
        Index("ix_comparison_flags_agency_sale", "agency_id", "sale_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    report_day_id: Mapped[int] = mapped_column(BigIntType)
    run_id: Mapped[int] = mapped_column(BigIntType)
    doc_number: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(16))
    field: Mapped[str | None] = mapped_column(String(16))
    app_value: Mapped[str | None] = mapped_column(Text)
    amadeus_value: Mapped[str | None] = mapped_column(Text)
    # A short hash of the ticket facts on both sides: a decision is kept only for the same facts.
    fingerprint: Mapped[str] = mapped_column(String(16))
    sale_id: Mapped[int | None] = mapped_column(BigIntType)
    amadeus_seq: Mapped[int | None] = mapped_column(Integer)
    responsible_sign: Mapped[str] = mapped_column(String(32))
    needs_validation: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    blocking: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    status: Mapped[str] = mapped_column(String(16), default=FLAG_OPEN)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, server_default=func.now()
    )


class DayExport(Base):
    """Append-only: one stored TJQ APRES workbook of a report day (``version`` 1, 2, ... one per
    close). Never updated or deleted (migration 0012: no UPDATE/DELETE policy on Postgres,
    triggers on SQLite); a reopened day that is closed again gets the next version."""

    __tablename__ = "day_exports"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "report_day_id"],
            ["report_days.agency_id", "report_days.id"],
            name="fk_day_exports_agency_report_day",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "created_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_day_exports_agency_created_by",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "agency_id", "report_day_id", "version", name="uq_day_exports_agency_day_version"
        ),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint(
            "length(sha256) = 64 AND rtrim(sha256, '0123456789abcdef') = ''", name="sha256_hex"
        ),
        CheckConstraint(
            "length(content) > 0 AND length(content) <= 5000000", name="content_nonempty"
        ),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    report_day_id: Mapped[int] = mapped_column(BigIntType)
    version: Mapped[int] = mapped_column(Integer)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    sha256: Mapped[str] = mapped_column(String(64))
    created_by_user_id: Mapped[int] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


# --- Phase B9: answering flags and the close gate (migration 0013) -------------------------------

STAGE_AGENT = "agent"
STAGE_VALIDATOR = "validator"
DECISION_STAGES = (STAGE_AGENT, STAGE_VALIDATOR)
CHOICE_AMADEUS_RIGHT = "amadeus_right"
CHOICE_MINE_RIGHT = "mine_right"
CHOICE_VOID_ENTRY = "void_entry"
CHOICE_ACKNOWLEDGED = "acknowledged"  # the agent keeps the entry and waits for a later report
# A ticket of the report that nobody entered is set aside: it was never a sale (decision 27,
# migration 0020). The Amadeus line stays; no sale is made; a validator must approve.
CHOICE_NOT_A_SALE = "not_a_sale"
CHOICE_VALIDATED = "validated"
CHOICE_REJECTED = "rejected"
AGENT_CHOICES = (
    CHOICE_AMADEUS_RIGHT,
    CHOICE_MINE_RIGHT,
    CHOICE_VOID_ENTRY,
    CHOICE_ACKNOWLEDGED,
    CHOICE_NOT_A_SALE,
)
VALIDATOR_CHOICES = (CHOICE_VALIDATED, CHOICE_REJECTED)
DECISION_CHOICES = (*AGENT_CHOICES, *VALIDATOR_CHOICES)
REASON_REQUIRED_CHOICES = (CHOICE_MINE_RIGHT, CHOICE_REJECTED, CHOICE_VOID_ENTRY, CHOICE_NOT_A_SALE)
ACK_PARTNER_LIST = "partner_list"
ACK_OVERRIDE = "override"
ACK_KINDS = (ACK_PARTNER_LIST, ACK_OVERRIDE)


class FlagDecision(Base):
    """Append-only: one answer of an agent or one decision of a validator on a flag (who, when,
    why, the old and the new value). Nothing is ever updated or deleted; the flag's own status
    says where it stands now. A reason of 5 characters or more is required for ``mine_right``,
    ``rejected``, ``void_entry`` and ``not_a_sale`` (the last one since migration 0020)."""

    __tablename__ = "flag_decisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "flag_id"],
            ["comparison_flags.agency_id", "comparison_flags.id"],
            name="fk_flag_decisions_agency_flag",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "actor_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_flag_decisions_agency_actor",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in_list("stage", DECISION_STAGES), name="stage"),
        CheckConstraint(_in_list("choice", DECISION_CHOICES), name="choice"),
        CheckConstraint(
            f"(stage = 'agent') = ({_in_list('choice', AGENT_CHOICES)})",
            name="stage_matches_choice",
        ),
        CheckConstraint(
            f"NOT ({_in_list('choice', REASON_REQUIRED_CHOICES)}) OR "
            f"(reason IS NOT NULL AND length(trim(reason)) >= {MIN_REASON_LENGTH})",
            name="reason_required",
        ),
        Index("ix_flag_decisions_agency_flag", "agency_id", "flag_id", "id"),
        Index("ix_flag_decisions_agency_actor", "agency_id", "actor_user_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    flag_id: Mapped[int] = mapped_column(BigIntType)
    stage: Mapped[str] = mapped_column(String(16))
    choice: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(Text)
    old_value: Mapped[str | None] = mapped_column(Text)
    new_value: Mapped[str | None] = mapped_column(Text)
    # The version of the sale the agent looked at: a validator applies the answer only to that one.
    sale_version_no: Mapped[int | None] = mapped_column(Integer)
    actor_user_id: Mapped[int] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


class DayAcknowledgement(Base):
    """Append-only: somebody with the right to validate money has seen something that cannot be
    settled by a flag. ``partner_list``: the partner tickets that are not in the Amadeus report
    (``digest`` identifies the list seen, ``run_id`` the run that produced it). ``override``: a
    one-off partner fee was approved (``sale_id`` and ``version_no`` of the sale as seen, and a
    ``digest`` of the fee and its reason, so an edit that keeps the same fee stays approved)."""

    __tablename__ = "day_acknowledgements"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "report_day_id"],
            ["report_days.agency_id", "report_days.id"],
            name="fk_day_acknowledgements_agency_report_day",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "run_id"],
            ["comparison_runs.agency_id", "comparison_runs.id"],
            name="fk_day_acknowledgements_agency_run",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "sale_id"],
            ["sales.agency_id", "sales.id"],
            name="fk_day_acknowledgements_agency_sale",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "actor_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_day_acknowledgements_agency_actor",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in_list("kind", ACK_KINDS), name="kind"),
        CheckConstraint("(kind = 'override') = (sale_id IS NOT NULL)", name="sale_iff_override"),
        CheckConstraint("(sale_id IS NULL) = (version_no IS NULL)", name="version_with_sale"),
        CheckConstraint("(kind = 'partner_list') = (run_id IS NOT NULL)", name="run_iff_list"),
        Index("ix_day_acknowledgements_agency_day", "agency_id", "report_day_id", "kind", "id"),
        Index("ix_day_acknowledgements_agency_sale", "agency_id", "sale_id"),
        Index("ix_day_acknowledgements_agency_run", "agency_id", "run_id"),
        Index("ix_day_acknowledgements_agency_actor", "agency_id", "actor_user_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    report_day_id: Mapped[int] = mapped_column(BigIntType)
    kind: Mapped[str] = mapped_column(String(16))
    run_id: Mapped[int | None] = mapped_column(BigIntType)
    sale_id: Mapped[int | None] = mapped_column(BigIntType)
    version_no: Mapped[int | None] = mapped_column(Integer)
    digest: Mapped[str] = mapped_column(String(16))
    actor_user_id: Mapped[int] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


# --- Phase D: AI usage and the agency's AI settings (migration 0014) -------------------------

AI_PURPOSES = ("screenshot", "chat")
AI_OUTCOMES = ("ok", "fallback", "error", "refused_budget")


class AiUsage(Base):
    """Append-only: one row for each call to the AI (or refusal to make one): who, when, which
    model, the tokens and the cost in micro-USD (1 000 000 = 1 USD). Never holds an image, a
    transcript or any text. The month-to-date sum of an agency is the budget check."""

    __tablename__ = "ai_usage"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "user_id"],
            ["users.agency_id", "users.id"],
            name="fk_ai_usage_agency_user",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in_list("purpose", AI_PURPOSES), name="purpose"),
        CheckConstraint(_in_list("outcome", AI_OUTCOMES), name="outcome"),
        CheckConstraint(
            "input_tokens >= 0 AND output_tokens >= 0 AND cost_micro_usd >= 0", name="nonneg"
        ),
        Index("ix_ai_usage_agency_created", "agency_id", "created_at"),
        Index("ix_ai_usage_agency_user", "agency_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    user_id: Mapped[int] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    purpose: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    cost_micro_usd: Mapped[int] = mapped_column(BigIntType)
    outcome: Mapped[str] = mapped_column(String(16))


class AgencyAiSettings(Base):
    """One row per agency at most: whether the AI is on for it and its monthly budget in
    micro-USD. No row means the defaults (on, ``AI_MONTHLY_BUDGET_USD``). Mutable, and edited
    only by ``python -m app ai-budget`` (owner connection): there is no operator screen yet."""

    __tablename__ = "agency_ai_settings"
    __table_args__ = (CheckConstraint("monthly_budget_micro_usd >= 0", name="budget_nonneg"),)

    agency_id: Mapped[int] = mapped_column(
        ForeignKey("agencies.id", ondelete="RESTRICT"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    monthly_budget_micro_usd: Mapped[int] = mapped_column(BigIntType)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, server_default=func.now()
    )


# --- Phase E: the in-app chat (migration 0015) ---------------------------------------------------

CHAT_USER = "user"
CHAT_APP = "app"
CHAT_ROLES = (CHAT_USER, CHAT_APP)
CHAT_MAX_TEXT = 4000


class ChatMessage(Base):
    """Append-only: one message of the chat, from the person (``user``) or from the application
    (``app``). The conversation belongs to ``user_id`` alone: nobody else reads it, not even a
    manager (every query filters on the session's user; the row-level policy is per agency). No
    ticket screenshot and no pasted Amadeus text is stored (a placeholder takes its place).
    Never updated or deleted (migration 0015: no UPDATE/DELETE policy on Postgres, triggers on
    SQLite)."""

    __tablename__ = "chat_messages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "user_id"],
            ["users.agency_id", "users.id"],
            name="fk_chat_messages_agency_user",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in_list("role", CHAT_ROLES), name="role"),
        CheckConstraint(f"length(text) BETWEEN 1 AND {CHAT_MAX_TEXT}", name="text_length"),
        Index("ix_chat_messages_agency_user_created", "agency_id", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    user_id: Mapped[int] = mapped_column(BigIntType)
    role: Mapped[str] = mapped_column(String(8))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


# --- Phase H4: the weekly advice of the AI (migration 0025) -------------------------------------

WEEKLY_ADVICE_MAX_TEXT = 2000
WEEKLY_ADVICE_ATTEMPTS = 2  # the first advice of a week, and one regeneration
WEEKLY_ADVICE_DATE_FLOOR = "2020-01-01"


class WeeklyAdvice(Base):
    """Append-only: the advice the AI gave on one week (Monday ``week_start`` to Sunday) of an
    agency, from the week's totals only (docs/design/18-reports-plan.md, H4). ``attempt`` 1 is the
    first advice; 2 the one regeneration the manager may ask for; the newest is shown. ``text`` is
    the model's answer as cleaned (plain text, untrusted: always shown escaped). ``provisional``:
    the week held a day not closed when it was asked. Never updated or deleted (no UPDATE/DELETE
    policy on Postgres, triggers on both databases)."""

    __tablename__ = "weekly_advice"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "created_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_weekly_advice_agency_user",
            ondelete="RESTRICT",
        ),
        CheckConstraint(f"attempt BETWEEN 1 AND {WEEKLY_ADVICE_ATTEMPTS}", name="attempt"),
        CheckConstraint(f"length(text) BETWEEN 1 AND {WEEKLY_ADVICE_MAX_TEXT}", name="text_length"),
        CheckConstraint(f"week_start >= '{WEEKLY_ADVICE_DATE_FLOOR}'", name="week_floor"),
        UniqueConstraint(
            "agency_id", "week_start", "attempt", name="uq_weekly_advice_agency_week_attempt"
        ),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    week_start: Mapped[date] = mapped_column(Date)
    attempt: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    provisional: Mapped[bool] = mapped_column(Boolean)
    model: Mapped[str] = mapped_column(String(64))
    created_by_user_id: Mapped[int] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


# --- Phase F: partner accounts (migration 0017) ----------------------------------------------

PERIOD_OPEN = "open"
PERIOD_CLOSED = "closed"
PERIOD_STATUSES = (PERIOD_OPEN, PERIOD_CLOSED)
ENTRY_OPENING = "OPENING"
ENTRY_ADM = "ADM"
ENTRY_RFND = "RFND"
ENTRY_CHANGEMENT = "CHANGEMENT"
ENTRY_AJUSTEMENT = "AJUSTEMENT"
ENTRY_CORRECTION = "CORRECTION"
ENTRY_KINDS = (
    ENTRY_OPENING,
    ENTRY_ADM,
    ENTRY_RFND,
    ENTRY_CHANGEMENT,
    ENTRY_AJUSTEMENT,
    ENTRY_CORRECTION,
)
ENTRY_SOURCE_MANUAL = "manual"
ENTRY_SOURCE_AMADEUS = "amadeus"  # an RFND proposed from the Amadeus report (F4)
ENTRY_SOURCE_SYSTEM = "system"  # an automatic CORRECTION after a closed period
ENTRY_SOURCES = (ENTRY_SOURCE_MANUAL, ENTRY_SOURCE_AMADEUS, ENTRY_SOURCE_SYSTEM)
DECISION_APPROVE = "approve"  # an AJUSTEMENT, by the manager
DECISION_CONFIRM = "confirm"  # an RFND proposed from Amadeus, by the accountant or the manager
DECISION_REJECT = "reject"
ENTRY_DECISIONS = (DECISION_APPROVE, DECISION_CONFIRM, DECISION_REJECT)
# A partner pays with money: "credit" is how a ticket is sold on account, never how it is paid.
PARTNER_PAYMENT_METHODS = tuple(m for m in PAYMENT_METHODS if m != "credit")
MAX_PAYMENT_REFERENCE = 64
# F2's idempotency key of a form post (a double click writes one line, not two).
MAX_REQUEST_KEY = 64
REQUEST_KEY_CHECK = f"request_key IS NULL OR length(request_key) BETWEEN 1 AND {MAX_REQUEST_KEY}"
# No partner line or payment is dated before this day (migration 0019): a typed year such as 0001
# or 2002 would make every account walk thousands of half-months, and nothing is ever deleted.
PARTNER_DATE_FLOOR = "2020-01-01"
# The only decisions a line can take: approve / reject an AJUSTEMENT, confirm / reject an RFND
# proposed from Amadeus (``partner_entry_decisions`` copies the entry's kind and source).
DECISION_FITS_ENTRY_CHECK = (
    "(entry_kind = 'AJUSTEMENT' AND decision IN ('approve', 'reject')) OR "
    "(entry_kind = 'RFND' AND entry_source = 'amadeus' AND decision IN ('confirm', 'reject'))"
)
# Postgres only: on SQLite NUMERIC is stored as a float, so an exact equality is not reliable.
CLOSING_RECONCILES_CHECK = (
    "status <> 'closed' OR "
    "closing_balance = opening_balance + sales_total + entries_total - payments_total"
)
# The frozen-at-close columns of a period: all NULL while open, all set once closed.
PERIOD_FROZEN_COLUMNS = (
    "opening_balance",
    "sales_total",
    "entries_total",
    "payments_total",
    "closing_balance",
    "closed_at",
    "closed_by_user_id",
    "snapshot",
)
# SQL NULL (not the JSON ``null``) for an open period's snapshot, so the CHECK below holds.
SnapshotType = JSON(none_as_null=True).with_variant(
    postgresql.JSONB(none_as_null=True), "postgresql"
)


class _DayAfter(FunctionElement[date]):
    """``date + 1 day`` inside a CHECK, written for each database (there is no portable SQL)."""

    type = Date()
    inherit_cache = True
    name = "day_after"


@compiles(_DayAfter)
def _day_after_default(element: _DayAfter, compiler: SQLCompiler, **kw: Any) -> str:
    return f"({compiler.process(element.clauses, **kw)} + 1)"


@compiles(_DayAfter, "sqlite")
def _day_after_sqlite(element: _DayAfter, compiler: SQLCompiler, **kw: Any) -> str:
    return f"date({compiler.process(element.clauses, **kw)}, '+1 day')"


def _day_of(name: str) -> ColumnElement[int]:
    return extract("day", column(name))


def _period_dates_check() -> ColumnElement[bool]:
    """1 -> 15, or 16 -> the last day of the same month (the day after it is a 1st)."""
    start, end = column("start_date", Date()), column("end_date", Date())
    same_month = and_(
        extract("year", start) == extract("year", end),
        extract("month", start) == extract("month", end),
    )
    return and_(
        same_month,
        or_(
            and_(_day_of("start_date") == 1, _day_of("end_date") == 15),
            and_(_day_of("start_date") == 16, extract("day", _DayAfter(end)) == 1),
        ),
    )


def _frozen_check() -> str:
    unset = " AND ".join(f"{c} IS NULL" for c in PERIOD_FROZEN_COLUMNS)
    stamped = " AND ".join(f"{c} IS NOT NULL" for c in PERIOD_FROZEN_COLUMNS)
    return f"(status = '{PERIOD_OPEN}' AND {unset}) OR (status = '{PERIOD_CLOSED}' AND {stamped})"


class ClosedPeriodError(RuntimeError):
    """A closed partner period was about to change or be deleted: it is frozen for good."""


class PartnerPeriod(Base):
    """One half-month of one partner's account: 1-15 or 16-end of month, ``open`` -> ``closed``.

    Built on demand (no row for an empty period before the partner's first activity). While open
    every frozen-at-close column is NULL; closing writes them all in one UPDATE (the totals, the
    balance, who and when, and ``snapshot``, the lines as sent), and from then on the row NEVER
    changes and is never deleted. A period is born open, and the close is its only UPDATE: the
    partner, the dates and the creation stamp never change. Guards (migration 0017): on Postgres
    ``tenant_insert`` admits open rows only, ``tenant_update`` sees open rows and admits closed
    results only, a trigger refuses any other change, and there is no DELETE policy; on SQLite
    triggers do the same; and the ORM refuses the flush (``ClosedPeriodError``, below). Once a
    period is closed, no line, payment or decision dated inside it can be inserted (BEFORE
    INSERT triggers): a late correction goes into the next open period as a ``CORRECTION``.
    """

    __tablename__ = "partner_periods"
    __table_args__ = (
        # Also the period lookup: one partner's period starting on a day.
        UniqueConstraint(
            "agency_id", "partner_id", "start_date", name="uq_partner_periods_agency_partner_start"
        ),
        ForeignKeyConstraint(
            ["agency_id", "partner_id"],
            ["partners.agency_id", "partners.id"],
            name="fk_partner_periods_agency_partner",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "closed_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_partner_periods_agency_closed_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in_list("status", PERIOD_STATUSES), name="status"),
        CheckConstraint(_day_of("start_date").in_([1, 16]), name="start_day"),
        CheckConstraint(_period_dates_check(), name="end_date"),
        CheckConstraint(_frozen_check(), name="frozen_iff_closed"),
        CheckConstraint(CLOSING_RECONCILES_CHECK, name="closing_reconciles").ddl_if(
            dialect="postgresql"
        ),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    partner_id: Mapped[int] = mapped_column(BigIntType)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(8), default=PERIOD_OPEN)
    # Frozen at close. A positive balance means the partner owes the agency.
    opening_balance: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    sales_total: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    entries_total: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    payments_total: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    closing_balance: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    closed_by_user_id: Mapped[int | None] = mapped_column(BigIntType)
    snapshot: Mapped[dict[str, Any] | None] = mapped_column(SnapshotType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


@event.listens_for(PartnerPeriod, "before_insert")
def _refuse_inserting_a_closed_period(_mapper: Any, _conn: Any, target: PartnerPeriod) -> None:
    if target.status is not None and target.status != PERIOD_OPEN:
        raise ClosedPeriodError("a partner period is born open: close it with an update")


@event.listens_for(PartnerPeriod, "before_update")
def _refuse_changing_a_closed_period(_mapper: Any, _conn: Any, target: PartnerPeriod) -> None:
    history = inspect(target).attrs.status.history
    before = history.deleted[0] if history.deleted else target.status
    if before == PERIOD_CLOSED:
        raise ClosedPeriodError(f"partner period {target.id} is closed: it never changes")


@event.listens_for(PartnerPeriod, "before_delete")
def _refuse_deleting_a_period(_mapper: Any, _conn: Any, target: PartnerPeriod) -> None:
    raise ClosedPeriodError(f"partner period {target.id} is never deleted")


class PartnerEntry(Base):
    """Append-only: one line of a partner account typed by a person, proposed from Amadeus or
    written by the application.

    ``amount`` is signed, positive when the partner owes more: ``ADM`` and ``CHANGEMENT`` > 0,
    ``RFND`` < 0, ``AJUSTEMENT`` and ``CORRECTION`` non-zero, ``OPENING`` (the balance carried
    from the partner's spreadsheet on switch-over day, at most one per partner) any sign. A
    reason is always required. ``source``: ``manual``; ``amadeus`` (an RFND proposed from the
    report, with its ticket number, until confirmed); ``system`` (the ``CORRECTION`` of a sale
    changed after its period closed, pointing at that sale). An ``AJUSTEMENT`` and an ``amadeus``
    RFND count only once a ``partner_entry_decisions`` row approves / confirms them
    (``app.partner_ledger``). A mistake is fixed by another line, never by an edit.
    """

    __tablename__ = "partner_entries"
    __table_args__ = (
        # Target of the decisions' composite foreign key: a decision states the kind and the
        # source of its entry, and this key holds them to the entry's own.
        UniqueConstraint(
            "agency_id", "id", "kind", "source", name="uq_partner_entries_agency_id_kind_source"
        ),
        ForeignKeyConstraint(
            ["agency_id", "partner_id"],
            ["partners.agency_id", "partners.id"],
            name="fk_partner_entries_agency_partner",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "sale_id"],
            ["sales.agency_id", "sales.id"],
            name="fk_partner_entries_agency_sale",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "created_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_partner_entries_agency_created_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in_list("kind", ENTRY_KINDS), name="kind"),
        CheckConstraint(_in_list("source", ENTRY_SOURCES), name="source"),
        CheckConstraint(
            "(kind NOT IN ('ADM', 'CHANGEMENT') OR amount > 0) "
            "AND (kind <> 'RFND' OR amount < 0) "
            "AND (kind NOT IN ('AJUSTEMENT', 'CORRECTION') OR amount <> 0)",
            name="amount_sign",
        ),
        CheckConstraint(f"length(trim(reason)) >= {MIN_REASON_LENGTH}", name="reason_length"),
        CheckConstraint("(kind = 'CORRECTION') = (source = 'system')", name="correction_is_system"),
        CheckConstraint(
            "source <> 'amadeus' OR (kind = 'RFND' AND doc_number IS NOT NULL)",
            name="amadeus_is_refund_with_ticket",
        ),
        CheckConstraint("sale_id IS NULL OR kind = 'CORRECTION'", name="sale_only_on_correction"),
        CheckConstraint("doc_number IS NULL OR kind = 'RFND'", name="doc_number_only_on_refund"),
        CheckConstraint(f"doc_number IS NULL OR ({DOC_NUMBER_CHECK})", name="doc_number_format"),
        CheckConstraint(REQUEST_KEY_CHECK, name="request_key_length"),
        CheckConstraint(f"entry_date >= '{PARTNER_DATE_FLOOR}'", name="entry_date_floor"),
        # The lines of one partner over a date range (the account, the statement).
        Index("ix_partner_entries_agency_partner_date", "agency_id", "partner_id", "entry_date"),
        # The foreign key's column: the corrections written for a sale.
        Index("ix_partner_entries_agency_sale", "agency_id", "sale_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    partner_id: Mapped[int] = mapped_column(BigIntType)
    entry_date: Mapped[date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(String(16))
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    reason: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(8), default=ENTRY_SOURCE_MANUAL)
    sale_id: Mapped[int | None] = mapped_column(BigIntType)
    doc_number: Mapped[str | None] = mapped_column(String(15))
    created_by_user_id: Mapped[int] = mapped_column(BigIntType)
    request_key: Mapped[str | None] = mapped_column(String(MAX_REQUEST_KEY))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


# At most one opening balance per partner: a partial unique index, on SQLite and Postgres alike.
Index(
    "ix_partner_entries_one_opening",
    PartnerEntry.agency_id,
    PartnerEntry.partner_id,
    unique=True,
    sqlite_where=PartnerEntry.kind == ENTRY_OPENING,
    postgresql_where=PartnerEntry.kind == ENTRY_OPENING,
)
# A request key is used once per agency (rows without one are not limited).
Index(
    "ix_partner_entries_request_key",
    PartnerEntry.agency_id,
    PartnerEntry.request_key,
    unique=True,
    sqlite_where=PartnerEntry.request_key.is_not(None),
    postgresql_where=PartnerEntry.request_key.is_not(None),
)


class PartnerEntryDecision(Base):
    """Append-only: the one decision on an entry that needs one. ``approve`` / ``reject`` of an
    ``AJUSTEMENT`` (the manager); ``confirm`` / ``reject`` of an RFND proposed from Amadeus (the
    accountant or the manager). ``UNIQUE (agency_id, entry_id)``: decided once, never changed.
    ``entry_kind`` and ``entry_source`` copy the entry's, held to them by the composite foreign
    key, so the database refuses a decision that does not fit its entry (CHECK). Who may take
    it is the application's rule (F2)."""

    __tablename__ = "partner_entry_decisions"
    __table_args__ = (
        UniqueConstraint("agency_id", "entry_id", name="uq_partner_entry_decisions_agency_entry"),
        ForeignKeyConstraint(
            ["agency_id", "entry_id", "entry_kind", "entry_source"],
            [
                "partner_entries.agency_id",
                "partner_entries.id",
                "partner_entries.kind",
                "partner_entries.source",
            ],
            name="fk_partner_entry_decisions_agency_entry",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "decided_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_partner_entry_decisions_agency_decided_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in_list("decision", ENTRY_DECISIONS), name="decision"),
        CheckConstraint(DECISION_FITS_ENTRY_CHECK, name="decision_fits_entry"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    entry_id: Mapped[int] = mapped_column(BigIntType)
    entry_kind: Mapped[str] = mapped_column(String(16))
    entry_source: Mapped[str] = mapped_column(String(8))
    decision: Mapped[str] = mapped_column(String(8))
    decided_by_user_id: Mapped[int] = mapped_column(BigIntType)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


class PartnerPayment(Base):
    """Append-only: money received from a partner, not tied to tickets. ``amount`` > 0, a method
    of the sales' payment list except ``credit``, an optional short reference (a cheque or
    transfer number), who received it and who recorded it (the accountant or the manager). A
    mistake is fixed by an ``AJUSTEMENT``, never by an edit."""

    __tablename__ = "partner_payments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "partner_id"],
            ["partners.agency_id", "partners.id"],
            name="fk_partner_payments_agency_partner",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "received_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_partner_payments_agency_received_by",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "recorded_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_partner_payments_agency_recorded_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint(_in_list("method", PARTNER_PAYMENT_METHODS), name="method"),
        CheckConstraint(
            f"reference IS NULL OR length(trim(reference)) BETWEEN 1 AND {MAX_PAYMENT_REFERENCE}",
            name="reference_length",
        ),
        CheckConstraint(REQUEST_KEY_CHECK, name="request_key_length"),
        CheckConstraint(f"paid_on >= '{PARTNER_DATE_FLOOR}'", name="paid_on_floor"),
        # The payments of one partner over a date range (the account, the statement).
        Index("ix_partner_payments_agency_partner_paid_on", "agency_id", "partner_id", "paid_on"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    partner_id: Mapped[int] = mapped_column(BigIntType)
    paid_on: Mapped[date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    method: Mapped[str] = mapped_column(String(16))
    reference: Mapped[str | None] = mapped_column(String(MAX_PAYMENT_REFERENCE))
    received_by_user_id: Mapped[int] = mapped_column(BigIntType)
    recorded_by_user_id: Mapped[int] = mapped_column(BigIntType)
    request_key: Mapped[str | None] = mapped_column(String(MAX_REQUEST_KEY))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


Index(
    "ix_partner_payments_request_key",
    PartnerPayment.agency_id,
    PartnerPayment.request_key,
    unique=True,
    sqlite_where=PartnerPayment.request_key.is_not(None),
    postgresql_where=PartnerPayment.request_key.is_not(None),
)


# --- Phase F, slice F3: the agency's own details (migration 0018) ----------------------------

# Every detail printed in the header of a partner statement (and, later, of an invoice): the
# column and its longest value. All optional: a missing one is left out of the header.
AGENCY_DETAIL_LIMITS: dict[str, int] = {
    "name_fr": 120,
    "name_ar": 120,
    "address": 300,
    "phones": 120,
    "email": 120,
    "nif": 40,
    "bank_name": 120,
    "bank_account": 60,
    "bankily": 40,
    "masrvi": 40,
    "sedad": 40,
}


class AgencyDetails(Base):
    """One row per agency at most: the details the agency prints on its documents. Written by
    a manager through « Coordonnées de l'agence » (``app/agency_details.py``); the accountant
    reads them. A separate tenant table because the application role only reads ``agencies``.
    ``request_key`` is the key of the last form that saved the row (a double click saves once).
    Never deleted (migration 0018: no DELETE policy or grant)."""

    __tablename__ = "agency_details"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "updated_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_agency_details_agency_user",
            ondelete="RESTRICT",
        ),
        *(
            CheckConstraint(
                f"{column} IS NULL OR length({column}) BETWEEN 1 AND {limit}",
                name=f"{column}_length",
            )
            for column, limit in AGENCY_DETAIL_LIMITS.items()
        ),
        CheckConstraint(REQUEST_KEY_CHECK, name="request_key_length"),
    )

    agency_id: Mapped[int] = mapped_column(
        ForeignKey("agencies.id", ondelete="RESTRICT"), primary_key=True
    )
    name_fr: Mapped[str | None] = mapped_column(String(AGENCY_DETAIL_LIMITS["name_fr"]))
    name_ar: Mapped[str | None] = mapped_column(String(AGENCY_DETAIL_LIMITS["name_ar"]))
    address: Mapped[str | None] = mapped_column(String(AGENCY_DETAIL_LIMITS["address"]))
    phones: Mapped[str | None] = mapped_column(String(AGENCY_DETAIL_LIMITS["phones"]))
    email: Mapped[str | None] = mapped_column(String(AGENCY_DETAIL_LIMITS["email"]))
    nif: Mapped[str | None] = mapped_column(String(AGENCY_DETAIL_LIMITS["nif"]))
    bank_name: Mapped[str | None] = mapped_column(String(AGENCY_DETAIL_LIMITS["bank_name"]))
    bank_account: Mapped[str | None] = mapped_column(String(AGENCY_DETAIL_LIMITS["bank_account"]))
    bankily: Mapped[str | None] = mapped_column(String(AGENCY_DETAIL_LIMITS["bankily"]))
    masrvi: Mapped[str | None] = mapped_column(String(AGENCY_DETAIL_LIMITS["masrvi"]))
    sedad: Mapped[str | None] = mapped_column(String(AGENCY_DETAIL_LIMITS["sedad"]))
    request_key: Mapped[str | None] = mapped_column(String(MAX_REQUEST_KEY))
    updated_by_user_id: Mapped[int] = mapped_column(BigIntType)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


# --- Phase G1: clients (migration 0021) -----------------------------------------------------

LINK_LINKED = "linked"  # the sale belongs to ``client_id``
# Waiting in « Ventes sans client », with ``suggested_client_id`` where there is one:
LINK_SAME_PHONE = "same_phone"  # the phone is a client's, the name is not
LINK_SAME_NAME = "same_name"  # one client has the name, and a phone is on one side or the other
LINK_AMBIGUOUS = "ambiguous"  # several clients fit
LINK_CHANGED = "changed"  # a person had chosen its client, then the sale's name or phone changed
LINK_NO_NAME = "no_name"  # « CLIENT » or another placeholder (decision 25)
LINK_FAILED = "failed"  # the matching raised an error: shown to the accountant, never lost
LINK_NOT_DIRECT = "not_direct"  # a partner sale: it belongs to the partner's account
# Taken off its client: by a person (« Remettre à vérifier »), or because the remembered pair that
# linked it was withdrawn. A person settles it, sale by sale.
LINK_RECHECK = "recheck"
LINK_STATUSES = (
    LINK_LINKED, LINK_SAME_PHONE, LINK_SAME_NAME, LINK_AMBIGUOUS, LINK_CHANGED, LINK_NO_NAME,
    LINK_FAILED, LINK_NOT_DIRECT, LINK_RECHECK,
)  # fmt: skip
LINK_WAITING = (
    LINK_SAME_PHONE, LINK_SAME_NAME, LINK_AMBIGUOUS, LINK_CHANGED, LINK_NO_NAME, LINK_FAILED,
    LINK_RECHECK,
)  # fmt: skip
# The only ones a person may confirm a whole group of in one click; the others go sale by sale.
LINK_GROUPABLE = (LINK_SAME_PHONE, LINK_SAME_NAME)
# Why a link changed (``sale_client_events.reason``). ``via_alias``: linked by the matching
# through a remembered pair; ``pair_withdrawn``: that pair was withdrawn, the sale waits again;
# ``detached``: a person put the sale back to be checked.
LINK_REASONS = (
    "first", "sale_changed", "retry", "attached", "attached_new", "error", "via_alias",
    "pair_withdrawn", "detached",
)  # fmt: skip
# What happened to a remembered name (``client_alias_events.action``).
ALIAS_REMEMBERED = "remembered"  # a person confirmed the pair (name, phone)
ALIAS_FORMER_NAME = "former_name"  # a person renamed the client: its former name is kept
ALIAS_FORGOTTEN = "forgotten"  # « Oublier »
ALIAS_MOVED = "moved"  # the pair was attached to another client, or to its true owner
ALIAS_PHONE_CHANGED = "phone_changed"  # the client's phone was removed or changed
ALIAS_RENAMED = "renamed"  # the client took that name back: no former name any more
ALIAS_ACTIONS = (
    ALIAS_REMEMBERED, ALIAS_FORMER_NAME, ALIAS_FORGOTTEN, ALIAS_MOVED, ALIAS_PHONE_CHANGED,
    ALIAS_RENAMED,
)  # fmt: skip
MAX_CLIENT_NAME = 120
MAX_CLIENT_KEY = 480  # NFKC + casefold can expand a name


class Client(Base):
    """A person or a company that buys directly from the agency (a partner is not one).

    Written only by ``app/client_links.py`` (automatic) and ``app/clients.py`` (a person), under
    the agency's advisory lock. Never deleted, and ``code`` never changes, so a code is never
    reused. ``merged_into_id`` NULL means active. A merged client points straight at the client
    kept, which is always active itself (a later merge re-points it), so « everything of client
    X » is the rows whose ``client_id`` is X or a client merged into X: one level, never a chain.
    That is how sales are read, and how payments and invoices (G2, G3), which are append-only,
    can keep the client id they were written with.

    ``edited_by_user_id`` is the person who last set the name or the phone; NULL while the record
    only holds what a sale said."""

    __tablename__ = "clients"
    __table_args__ = (
        UniqueConstraint("agency_id", "id", name="uq_clients_agency_id_id"),
        UniqueConstraint("agency_id", "seq", name="uq_clients_agency_seq"),
        UniqueConstraint("agency_id", "code", name="uq_clients_agency_code"),
        ForeignKeyConstraint(
            ["agency_id", "merged_into_id"],
            ["clients.agency_id", "clients.id"],
            name="fk_clients_agency_merged_into",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "edited_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_clients_agency_edited_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint("seq >= 1", name="seq_positive"),
        CheckConstraint(
            "substr(code, 1, 2) = 'CU' AND length(code) BETWEEN 11 AND 24", name="code_format"
        ),
        CheckConstraint("length(trim(name)) >= 1", name="name_nonempty"),
        CheckConstraint("name_key <> ''", name="name_key_nonempty"),
        CheckConstraint(f"phone IS NULL OR ({PHONE_E164_CHECK})", name="phone_e164"),
        CheckConstraint("merged_into_id IS NULL OR merged_into_id <> id", name="not_into_itself"),
        CheckConstraint(REQUEST_KEY_CHECK, name="request_key_length"),
        Index("ix_clients_agency_name_key", "agency_id", "name_key"),
        Index("ix_clients_agency_phone", "agency_id", "phone"),
        Index("ix_clients_agency_merged_into", "agency_id", "merged_into_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    seq: Mapped[int] = mapped_column(Integer)
    code: Mapped[str] = mapped_column(String(24))
    name: Mapped[str] = mapped_column(String(MAX_CLIENT_NAME))
    name_key: Mapped[str] = mapped_column(String(MAX_CLIENT_KEY))
    phone: Mapped[str | None] = mapped_column(String(20))
    merged_into_id: Mapped[int | None] = mapped_column(BigIntType)
    edited_by_user_id: Mapped[int | None] = mapped_column(BigIntType)
    request_key: Mapped[str | None] = mapped_column(String(MAX_REQUEST_KEY))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, server_default=func.now()
    )


# One active client per phone; a client merged into another keeps the phone it had.
Index(
    "ix_clients_one_active_phone",
    Client.agency_id,
    Client.phone,
    unique=True,
    sqlite_where=and_(Client.phone.is_not(None), Client.merged_into_id.is_(None)),
    postgresql_where=and_(Client.phone.is_not(None), Client.merged_into_id.is_(None)),
)
Index(
    "ix_clients_request_key",
    Client.agency_id,
    Client.request_key,
    unique=True,
    sqlite_where=Client.request_key.is_not(None),
    postgresql_where=Client.request_key.is_not(None),
)


class ClientMerge(Base):
    """Append-only: which client was merged into which, by whom, when. ``Client.merged_into_id``
    follows later merges; this row keeps the decision as it was made."""

    __tablename__ = "client_merges"
    __table_args__ = (
        UniqueConstraint("agency_id", "merged_client_id", name="uq_client_merges_agency_merged"),
        ForeignKeyConstraint(
            ["agency_id", "merged_client_id"],
            ["clients.agency_id", "clients.id"],
            name="fk_client_merges_agency_merged",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "kept_client_id"],
            ["clients.agency_id", "clients.id"],
            name="fk_client_merges_agency_kept",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "merged_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_client_merges_agency_merged_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint("merged_client_id <> kept_client_id", name="two_clients"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    merged_client_id: Mapped[int] = mapped_column(BigIntType)
    kept_client_id: Mapped[int] = mapped_column(BigIntType)
    merged_by_user_id: Mapped[int] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


class SaleClient(Base):
    """Which client a sale belongs to: at most one row per sale, beside the append-only versions.

    ``sale_version`` is the version of the sale the row was settled for. A row that is missing or
    behind ``sales.current_version`` is simply work to do (``client_links.sync_sales``): that is
    how the sales stored before this table, and every later change, are picked up.
    ``chosen_by_user_id`` is set when a person attached the sale; the automatic matching then
    leaves it alone while the sale stays direct. ``client_id`` is the client it was attached to,
    even after that client was merged into another one.

    ``via_alias_id`` is the remembered pair (``client_aliases``) the matching linked it through:
    when that pair is withdrawn, the sale waits again. ``former_client_id`` is the client the sale
    belonged to before it started waiting, kept however often it changes while it waits, so a
    debt never vanishes (the rule G2 follows: plan 17, §3)."""

    __tablename__ = "sale_clients"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "sale_id"],
            ["sales.agency_id", "sales.id"],
            name="fk_sale_clients_agency_sale",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "client_id"],
            ["clients.agency_id", "clients.id"],
            name="fk_sale_clients_agency_client",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "chosen_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_sale_clients_agency_chosen_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in_list("status", LINK_STATUSES), name="status"),
        CheckConstraint("(status = 'linked') = (client_id IS NOT NULL)", name="client_iff_linked"),
        CheckConstraint("chosen_by_user_id IS NULL OR status = 'linked'", name="chosen_is_linked"),
        ForeignKeyConstraint(
            ["agency_id", "suggested_client_id"],
            ["clients.agency_id", "clients.id"],
            name="fk_sale_clients_agency_suggested",
            ondelete="RESTRICT",
        ),
        CheckConstraint("sale_version >= 0", name="sale_version_nonneg"),
        CheckConstraint(
            "suggested_client_id IS NULL OR status <> 'linked'", name="suggestion_is_waiting"
        ),
        CheckConstraint(f"phone IS NULL OR ({PHONE_E164_CHECK})", name="phone_e164"),
        ForeignKeyConstraint(
            ["agency_id", "via_alias_id"],
            ["client_aliases.agency_id", "client_aliases.id"],
            name="fk_sale_clients_agency_via_alias",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "former_client_id"],
            ["clients.agency_id", "clients.id"],
            name="fk_sale_clients_agency_former",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "via_alias_id IS NULL OR (status = 'linked' AND chosen_by_user_id IS NULL)",
            name="via_alias_is_automatic",
        ),
        CheckConstraint("former_client_id IS NULL OR status <> 'linked'", name="former_is_waiting"),
        Index("ix_sale_clients_agency_client", "agency_id", "client_id"),
        Index("ix_sale_clients_agency_status", "agency_id", "status", "suggested_client_id"),
        Index("ix_sale_clients_agency_via_alias", "agency_id", "via_alias_id"),
        Index("ix_sale_clients_agency_former", "agency_id", "former_client_id"),
    )

    agency_id: Mapped[int] = mapped_column(
        ForeignKey("agencies.id", ondelete="RESTRICT"), primary_key=True
    )
    sale_id: Mapped[int] = mapped_column(BigIntType, primary_key=True, autoincrement=False)
    client_id: Mapped[int | None] = mapped_column(BigIntType)
    status: Mapped[str] = mapped_column(String(12))
    sale_version: Mapped[int] = mapped_column(Integer)
    chosen_by_user_id: Mapped[int | None] = mapped_column(BigIntType)
    suggested_client_id: Mapped[int | None] = mapped_column(BigIntType)
    # What the sale said when the row was settled: its name key and its phone (as typed, E.164).
    name_key: Mapped[str | None] = mapped_column(String(MAX_CLIENT_KEY))
    phone: Mapped[str | None] = mapped_column(String(20))
    via_alias_id: Mapped[int | None] = mapped_column(BigIntType)
    former_client_id: Mapped[int | None] = mapped_column(BigIntType)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, server_default=func.now()
    )


class ClientAlias(Base):
    """A name a client is remembered by, besides its own.

    * A **pair** (``phone`` set): a person confirmed that a sale saying this name and this phone
      is the client's (« ESMAA » with the phone of « ESMA »); the next sale with exactly that pair
      goes to the client by itself, unless a client has that very name and phone (the owner wins).
    * A **former name** (``phone`` NULL): the client was renamed by a person. It only ever makes
      the client a suggestion, never a link.

    Read through ``Client.merged_into_id``. Never deleted and never edited: a pair that turns out
    wrong is **retired** (``retired_at``, by whom), and a new row is made when it moves to
    another client. At most one live pair per (name, phone); at most one live former name per
    client and name. What happened to each row is in ``client_alias_events``."""

    __tablename__ = "client_aliases"
    __table_args__ = (
        UniqueConstraint("agency_id", "id", name="uq_client_aliases_agency_id_id"),
        ForeignKeyConstraint(
            ["agency_id", "client_id"],
            ["clients.agency_id", "clients.id"],
            name="fk_client_aliases_agency_client",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "confirmed_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_client_aliases_agency_confirmed_by",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "retired_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_client_aliases_agency_retired_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint("length(trim(name)) >= 1", name="name_nonempty"),
        CheckConstraint("name_key <> ''", name="name_key_nonempty"),
        CheckConstraint(f"phone IS NULL OR ({PHONE_E164_CHECK})", name="phone_e164"),
        CheckConstraint(
            "(retired_at IS NULL) = (retired_by_user_id IS NULL)", name="retired_by_whom"
        ),
        Index("ix_client_aliases_agency_client", "agency_id", "client_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    client_id: Mapped[int] = mapped_column(BigIntType)
    name: Mapped[str] = mapped_column(String(MAX_CLIENT_NAME))  # as the sale or the form had it
    name_key: Mapped[str] = mapped_column(String(MAX_CLIENT_KEY))
    phone: Mapped[str | None] = mapped_column(String(20))
    confirmed_by_user_id: Mapped[int] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    retired_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    retired_by_user_id: Mapped[int | None] = mapped_column(BigIntType)


# One live pair per (name, phone); one live former name per client and name.
Index(
    "ix_client_aliases_live_pair",
    ClientAlias.agency_id,
    ClientAlias.name_key,
    ClientAlias.phone,
    unique=True,
    sqlite_where=and_(ClientAlias.phone.is_not(None), ClientAlias.retired_at.is_(None)),
    postgresql_where=and_(ClientAlias.phone.is_not(None), ClientAlias.retired_at.is_(None)),
)
Index(
    "ix_client_aliases_live_name",
    ClientAlias.agency_id,
    ClientAlias.name_key,
    ClientAlias.client_id,
    unique=True,
    sqlite_where=and_(ClientAlias.phone.is_(None), ClientAlias.retired_at.is_(None)),
    postgresql_where=and_(ClientAlias.phone.is_(None), ClientAlias.retired_at.is_(None)),
)


class ClientAliasEvent(Base):
    """Append-only history of the remembered names: which row, for which client, what happened
    (``action``), by whom, when. Ids only."""

    __tablename__ = "client_alias_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "alias_id"],
            ["client_aliases.agency_id", "client_aliases.id"],
            name="fk_client_alias_events_agency_alias",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "client_id"],
            ["clients.agency_id", "clients.id"],
            name="fk_client_alias_events_agency_client",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_client_alias_events_agency_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in_list("action", ALIAS_ACTIONS), name="action"),
        Index("ix_client_alias_events_agency_alias", "agency_id", "alias_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    alias_id: Mapped[int] = mapped_column(BigIntType)
    client_id: Mapped[int] = mapped_column(BigIntType)
    action: Mapped[str] = mapped_column(String(16))
    by_user_id: Mapped[int] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


class SaleClientEvent(Base):
    """Append-only history of the links: every change of a sale's status or client, why
    (``reason``), by whom (``by_user_id`` NULL = the automatic matching), when. Ids only."""

    __tablename__ = "sale_client_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "sale_id"],
            ["sales.agency_id", "sales.id"],
            name="fk_sale_client_events_agency_sale",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "client_id"],
            ["clients.agency_id", "clients.id"],
            name="fk_sale_client_events_agency_client",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "from_client_id"],
            ["clients.agency_id", "clients.id"],
            name="fk_sale_client_events_agency_from",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_sale_client_events_agency_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in_list("status", LINK_STATUSES), name="status"),
        CheckConstraint(_in_list("reason", LINK_REASONS), name="reason"),
        Index("ix_sale_client_events_agency_sale", "agency_id", "sale_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    sale_id: Mapped[int] = mapped_column(BigIntType)
    sale_version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(12))
    client_id: Mapped[int | None] = mapped_column(BigIntType)
    from_client_id: Mapped[int | None] = mapped_column(BigIntType)
    reason: Mapped[str] = mapped_column(String(16))
    by_user_id: Mapped[int | None] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


# --- Phase G2: client accounts (migration 0022) ---------------------------------------------

CLIENT_PAYMENT_PREFIX = "RG"
# Why a ticked sale stopped being one (``client_payment_choices.withdrawn_reason``).
CHOICE_UNDONE = "undone"  # a person withdrew it (« Retirer ce choix »)
CHOICE_PAYMENT_CANCELLED = "payment_cancelled"  # its payment's cancellation counts
CHOICE_REASONS = (CHOICE_UNDONE, CHOICE_PAYMENT_CANCELLED)
CLIENT_DECISIONS = (DECISION_APPROVE, DECISION_REJECT)
CLIENT_DATE_FLOOR = PARTNER_DATE_FLOOR


class ClientPayment(Base):
    """Append-only: money received from a client (decision 28: the accountant or the manager
    records it). ``number`` is ``RG<yymm>-<seq>``; ``seq`` is one unbroken running number per
    agency, given under the clients' advisory lock in the same transaction, never reused (a
    payment is never deleted). ``client_id`` is the client it was recorded for, read through
    ``Client.merged_into_id`` like everything else of a client. A mistake is cancelled
    (``client_payment_cancellations``), never edited."""

    __tablename__ = "client_payments"
    __table_args__ = (
        UniqueConstraint("agency_id", "id", name="uq_client_payments_agency_id_id"),
        UniqueConstraint("agency_id", "seq", name="uq_client_payments_agency_seq"),
        UniqueConstraint("agency_id", "number", name="uq_client_payments_agency_number"),
        ForeignKeyConstraint(
            ["agency_id", "client_id"],
            ["clients.agency_id", "clients.id"],
            name="fk_client_payments_agency_client",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "received_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_client_payments_agency_received_by",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "recorded_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_client_payments_agency_recorded_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint("seq >= 1", name="seq_positive"),
        CheckConstraint(
            f"substr(number, 1, 2) = '{CLIENT_PAYMENT_PREFIX}' "
            "AND length(number) BETWEEN 11 AND 24",
            name="number_format",
        ),
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint(_in_list("method", PARTNER_PAYMENT_METHODS), name="method"),
        CheckConstraint(
            f"reference IS NULL OR length(trim(reference)) BETWEEN 1 AND {MAX_PAYMENT_REFERENCE}",
            name="reference_length",
        ),
        CheckConstraint(REQUEST_KEY_CHECK, name="request_key_length"),
        CheckConstraint(f"paid_on >= '{CLIENT_DATE_FLOOR}'", name="paid_on_floor"),
        # The payments of a client (its account) and of the agency (« Comptes clients »).
        Index("ix_client_payments_agency_client_paid_on", "agency_id", "client_id", "paid_on"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    seq: Mapped[int] = mapped_column(Integer)
    number: Mapped[str] = mapped_column(String(24))
    client_id: Mapped[int] = mapped_column(BigIntType)
    paid_on: Mapped[date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    method: Mapped[str] = mapped_column(String(16))
    reference: Mapped[str | None] = mapped_column(String(MAX_PAYMENT_REFERENCE))
    received_by_user_id: Mapped[int] = mapped_column(BigIntType)
    recorded_by_user_id: Mapped[int] = mapped_column(BigIntType)
    request_key: Mapped[str | None] = mapped_column(String(MAX_REQUEST_KEY))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


Index(
    "ix_client_payments_request_key",
    ClientPayment.agency_id,
    ClientPayment.request_key,
    unique=True,
    sqlite_where=ClientPayment.request_key.is_not(None),
    postgresql_where=ClientPayment.request_key.is_not(None),
)


class ClientPaymentChoice(Base):
    """A sale the accountant ticked on a payment: it is paid first by that payment (the rest of
    the money follows the oldest unpaid sales, ``app/client_ledger.py``). Only the choice is
    stored, never an amount: correcting a sale rebalances the account by itself. A sale with a
    live choice keeps its client (``client_links.may_change_client``) until the choice is
    withdrawn. Never deleted and never edited, only withdrawn once (``withdrawn_at``, by whom,
    why: a trigger). The foreign key names the sale's link (``sale_clients``), not the sale, so
    recording a payment never waits for, nor holds up, an agent saving that sale."""

    __tablename__ = "client_payment_choices"
    __table_args__ = (
        UniqueConstraint(
            "agency_id", "payment_id", "sale_id", name="uq_client_payment_choices_payment_sale"
        ),
        ForeignKeyConstraint(
            ["agency_id", "payment_id"],
            ["client_payments.agency_id", "client_payments.id"],
            name="fk_client_payment_choices_agency_payment",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "sale_id"],
            ["sale_clients.agency_id", "sale_clients.sale_id"],
            name="fk_client_payment_choices_agency_sale",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "withdrawn_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_client_payment_choices_agency_withdrawn_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "(withdrawn_at IS NULL) = (withdrawn_by_user_id IS NULL)", name="withdrawn_by_whom"
        ),
        CheckConstraint(
            "(withdrawn_at IS NULL) = (withdrawn_reason IS NULL)", name="withdrawn_why"
        ),
        CheckConstraint(
            "withdrawn_reason IS NULL OR " + _in_list("withdrawn_reason", CHOICE_REASONS),
            name="withdrawn_reason",
        ),
        # « May this sale change client? » (every link move asks it).
        Index("ix_client_payment_choices_agency_sale", "agency_id", "sale_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    payment_id: Mapped[int] = mapped_column(BigIntType)
    sale_id: Mapped[int] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    withdrawn_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    withdrawn_by_user_id: Mapped[int | None] = mapped_column(BigIntType)
    withdrawn_reason: Mapped[str | None] = mapped_column(String(20))


class ClientRefund(Base):
    """Append-only: money given back to a client (the owner refunds a client when a ticket is
    cancelled). ``sale_id`` set and ``at_counter``: cash given back for a counter sale, which
    moves no balance (``beyond_limit``: the manager confirmed going beyond its limit);
    otherwise it gives back the client's credit. ``needs_approval``: the accountant entered it
    and it counts only once the manager approves it (``client_account_decisions``); the
    manager's own counts at once."""

    __tablename__ = "client_refunds"
    __table_args__ = (
        UniqueConstraint("agency_id", "id", name="uq_client_refunds_agency_id_id"),
        ForeignKeyConstraint(
            ["agency_id", "client_id"],
            ["clients.agency_id", "clients.id"],
            name="fk_client_refunds_agency_client",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "sale_id"],
            ["sale_clients.agency_id", "sale_clients.sale_id"],
            name="fk_client_refunds_agency_sale",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "created_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_client_refunds_agency_created_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint(_in_list("method", PARTNER_PAYMENT_METHODS), name="method"),
        CheckConstraint(
            f"reference IS NULL OR length(trim(reference)) BETWEEN 1 AND {MAX_PAYMENT_REFERENCE}",
            name="reference_length",
        ),
        CheckConstraint(f"length(trim(reason)) >= {MIN_REASON_LENGTH}", name="reason_length"),
        CheckConstraint("NOT at_counter OR sale_id IS NOT NULL", name="counter_names_a_sale"),
        CheckConstraint("NOT beyond_limit OR at_counter", name="beyond_limit_at_counter"),
        CheckConstraint("NOT (beyond_limit AND needs_approval)", name="beyond_limit_by_manager"),
        CheckConstraint(REQUEST_KEY_CHECK, name="request_key_length"),
        CheckConstraint(f"refunded_on >= '{CLIENT_DATE_FLOOR}'", name="refunded_on_floor"),
        Index("ix_client_refunds_agency_client", "agency_id", "client_id"),
        Index("ix_client_refunds_agency_sale", "agency_id", "sale_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    client_id: Mapped[int] = mapped_column(BigIntType)
    refunded_on: Mapped[date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    method: Mapped[str] = mapped_column(String(16))
    reference: Mapped[str | None] = mapped_column(String(MAX_PAYMENT_REFERENCE))
    reason: Mapped[str] = mapped_column(Text)
    sale_id: Mapped[int | None] = mapped_column(BigIntType)
    at_counter: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    needs_approval: Mapped[bool] = mapped_column(Boolean)
    # the manager confirmed going beyond the counter limit (up to the sale's price rises)
    beyond_limit: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_by_user_id: Mapped[int] = mapped_column(BigIntType)
    request_key: Mapped[str | None] = mapped_column(String(MAX_REQUEST_KEY))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


Index(
    "ix_client_refunds_request_key",
    ClientRefund.agency_id,
    ClientRefund.request_key,
    unique=True,
    sqlite_where=ClientRefund.request_key.is_not(None),
    postgresql_where=ClientRefund.request_key.is_not(None),
)


class ClientPaymentCancellation(Base):
    """Append-only: a payment recorded by mistake, cancelled with a reason. Like a refund, the
    accountant's waits for the manager; the manager's counts at once. Once it counts, the
    payment counts nothing and its ticked sales are withdrawn. The payment row never changes."""

    __tablename__ = "client_payment_cancellations"
    __table_args__ = (
        UniqueConstraint("agency_id", "id", name="uq_client_payment_cancellations_agency_id_id"),
        ForeignKeyConstraint(
            ["agency_id", "payment_id"],
            ["client_payments.agency_id", "client_payments.id"],
            name="fk_client_payment_cancellations_agency_payment",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "created_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_client_payment_cancellations_agency_created_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(f"length(trim(reason)) >= {MIN_REASON_LENGTH}", name="reason_length"),
        CheckConstraint(REQUEST_KEY_CHECK, name="request_key_length"),
        Index("ix_client_payment_cancellations_agency_payment", "agency_id", "payment_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    payment_id: Mapped[int] = mapped_column(BigIntType)
    reason: Mapped[str] = mapped_column(Text)
    needs_approval: Mapped[bool] = mapped_column(Boolean)
    created_by_user_id: Mapped[int] = mapped_column(BigIntType)
    request_key: Mapped[str | None] = mapped_column(String(MAX_REQUEST_KEY))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


Index(
    "ix_client_payment_cancellations_request_key",
    ClientPaymentCancellation.agency_id,
    ClientPaymentCancellation.request_key,
    unique=True,
    sqlite_where=ClientPaymentCancellation.request_key.is_not(None),
    postgresql_where=ClientPaymentCancellation.request_key.is_not(None),
)


class ClientAccountDecision(Base):
    """Append-only: the manager's one decision on a refund or a cancellation the accountant
    entered (exactly one of the two ids). Unique per item: decided once, never changed."""

    __tablename__ = "client_account_decisions"
    __table_args__ = (
        UniqueConstraint("agency_id", "refund_id", name="uq_client_account_decisions_refund"),
        UniqueConstraint(
            "agency_id", "cancellation_id", name="uq_client_account_decisions_cancellation"
        ),
        ForeignKeyConstraint(
            ["agency_id", "refund_id"],
            ["client_refunds.agency_id", "client_refunds.id"],
            name="fk_client_account_decisions_agency_refund",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "cancellation_id"],
            ["client_payment_cancellations.agency_id", "client_payment_cancellations.id"],
            name="fk_client_account_decisions_agency_cancellation",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "decided_by_user_id"],
            ["users.agency_id", "users.id"],
            name="fk_client_account_decisions_agency_decided_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint("(refund_id IS NULL) <> (cancellation_id IS NULL)", name="one_item"),
        CheckConstraint(_in_list("decision", CLIENT_DECISIONS), name="decision"),
        CheckConstraint(
            f"note IS NULL OR length(trim(note)) >= {MIN_REASON_LENGTH}", name="note_length"
        ),
        CheckConstraint(
            f"decision <> '{DECISION_REJECT}' OR note IS NOT NULL", name="reject_has_note"
        ),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    refund_id: Mapped[int | None] = mapped_column(BigIntType)
    cancellation_id: Mapped[int | None] = mapped_column(BigIntType)
    decision: Mapped[str] = mapped_column(String(8))
    decided_by_user_id: Mapped[int] = mapped_column(BigIntType)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


# --- Phase G3: client invoices (migration 0023) ---------------------------------------------

CLIENT_INVOICE_PREFIX = "FA"
CLIENT_CREDIT_NOTE_PREFIX = "AV"
INVOICE_DUE_DAYS = 15  # decision 6: due 15 days after the invoice date
# Why a sale stopped being held by an invoice (``client_invoice_sales.released_reason``).
RELEASE_CREDIT_NOTE = "credit_note"  # the invoice was cancelled by a credit note
INVOICE_RELEASE_REASONS = (RELEASE_CREDIT_NOTE,)
MAX_DOC_NUMBER = 15
MAX_PAX_NAME = 120
MAX_RLOC = 16


def _number_check(prefix: str) -> CheckConstraint:
    return CheckConstraint(
        f"substr(number, 1, 2) = '{prefix}' AND length(number) BETWEEN 11 AND 24",
        name="number_format",
    )


def _users_fk(column: str, name: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["agency_id", column], ["users.agency_id", "users.id"], name=name, ondelete="RESTRICT"
    )


class ClientInvoice(Base):
    """Append-only: an invoice issued to a client (decision 28: the accountant or the manager
    picks the client's unpaid credit sales). Frozen: it keeps its own copy of the client's name,
    phone and code and of the agency's details as printed (``agency_block``), and its lines
    (``client_invoice_lines``); ``total``, ``paid`` and ``remaining`` are those of its sales on
    the client's account at the moment of issue. It moves no balance: the debt comes from the
    sale. ``number`` is ``FA<yymm>-<seq>``, ``seq`` one unbroken running number per agency,
    given under the clients' advisory lock in the same transaction, never reused. A mistake is
    cancelled by a credit note (``client_credit_notes``), never edited."""

    __tablename__ = "client_invoices"
    __table_args__ = (
        UniqueConstraint("agency_id", "id", name="uq_client_invoices_agency_id_id"),
        UniqueConstraint("agency_id", "seq", name="uq_client_invoices_agency_seq"),
        UniqueConstraint("agency_id", "number", name="uq_client_invoices_agency_number"),
        ForeignKeyConstraint(
            ["agency_id", "client_id"],
            ["clients.agency_id", "clients.id"],
            name="fk_client_invoices_agency_client",
            ondelete="RESTRICT",
        ),
        _users_fk("created_by_user_id", "fk_client_invoices_agency_created_by"),
        CheckConstraint("seq >= 1", name="seq_positive"),
        _number_check(CLIENT_INVOICE_PREFIX),
        CheckConstraint("total > 0", name="total_positive"),
        CheckConstraint("paid >= 0 AND remaining > 0", name="paid_and_remaining"),
        CheckConstraint("paid + remaining = total", name="adds_up"),
        CheckConstraint("due_on > issued_on", name="due_after_issue"),
        CheckConstraint(f"issued_on >= '{CLIENT_DATE_FLOOR}'", name="issued_on_floor"),
        CheckConstraint(
            f"length(trim(client_name)) BETWEEN 1 AND {MAX_CLIENT_NAME}", name="client_name_length"
        ),
        CheckConstraint(REQUEST_KEY_CHECK, name="request_key_length"),
        # A client's invoices (its account) and « Factures ».
        Index("ix_client_invoices_agency_client", "agency_id", "client_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    seq: Mapped[int] = mapped_column(Integer)
    number: Mapped[str] = mapped_column(String(24))
    client_id: Mapped[int] = mapped_column(BigIntType)
    issued_on: Mapped[date] = mapped_column(Date)
    due_on: Mapped[date] = mapped_column(Date)
    total: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    paid: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    remaining: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    client_name: Mapped[str] = mapped_column(String(MAX_CLIENT_NAME))
    client_phone: Mapped[str | None] = mapped_column(String(20))
    client_code: Mapped[str] = mapped_column(String(24))
    agency_block: Mapped[dict[str, Any]] = mapped_column(JSONType)
    created_by_user_id: Mapped[int] = mapped_column(BigIntType)
    request_key: Mapped[str | None] = mapped_column(String(MAX_REQUEST_KEY))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


Index(
    "ix_client_invoices_request_key",
    ClientInvoice.agency_id,
    ClientInvoice.request_key,
    unique=True,
    sqlite_where=ClientInvoice.request_key.is_not(None),
    postgresql_where=ClientInvoice.request_key.is_not(None),
)


class ClientInvoiceLine(Base):
    """Append-only: one line of an invoice, one per ticket, as printed. A sale with several
    tickets has one price (decision 21): its first line carries the P.B, what was paid and what
    remained at issue; the others carry 0. ``sale_version`` is the version invoiced, so a sale
    changed since is seen (« ne correspond plus aux ventes »). The foreign key names the sale's
    link (``sale_clients``), not the sale: an invoice never locks a sale an agent is saving."""

    __tablename__ = "client_invoice_lines"
    __table_args__ = (
        UniqueConstraint(
            "agency_id", "invoice_id", "position", name="uq_client_invoice_lines_position"
        ),
        ForeignKeyConstraint(
            ["agency_id", "invoice_id"],
            ["client_invoices.agency_id", "client_invoices.id"],
            name="fk_client_invoice_lines_agency_invoice",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "sale_id"],
            ["sale_clients.agency_id", "sale_clients.sale_id"],
            name="fk_client_invoice_lines_agency_sale",
            ondelete="RESTRICT",
        ),
        CheckConstraint("position >= 1", name="position_positive"),
        CheckConstraint("sale_version >= 1", name="sale_version_positive"),
        CheckConstraint("amount >= 0 AND paid >= 0 AND remaining >= 0", name="not_negative"),
        CheckConstraint("paid + remaining = amount", name="adds_up"),
        CheckConstraint("first_of_sale OR amount = 0", name="price_on_first_ticket"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    invoice_id: Mapped[int] = mapped_column(BigIntType)
    position: Mapped[int] = mapped_column(Integer)
    sale_id: Mapped[int] = mapped_column(BigIntType)
    sale_version: Mapped[int] = mapped_column(Integer)
    sale_day: Mapped[date] = mapped_column(Date)
    first_of_sale: Mapped[bool] = mapped_column(Boolean)
    doc_number: Mapped[str | None] = mapped_column(String(MAX_DOC_NUMBER))
    pax_name: Mapped[str | None] = mapped_column(String(MAX_PAX_NAME))
    rloc: Mapped[str | None] = mapped_column(String(MAX_RLOC))
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    paid: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    remaining: Mapped[Decimal] = mapped_column(Numeric(14, 2))


class ClientInvoiceSale(Base):
    """A sale held by an invoice: a sale is on at most one live invoice (the partial unique
    index), and keeps its client meanwhile (``client_links.may_change_client``). Never deleted
    and never edited, only released once when the invoice's credit note counts (``released_at``,
    by whom, why: a trigger). Its foreign key names the sale's link, not the sale."""

    __tablename__ = "client_invoice_sales"
    __table_args__ = (
        UniqueConstraint(
            "agency_id", "invoice_id", "sale_id", name="uq_client_invoice_sales_invoice_sale"
        ),
        ForeignKeyConstraint(
            ["agency_id", "invoice_id"],
            ["client_invoices.agency_id", "client_invoices.id"],
            name="fk_client_invoice_sales_agency_invoice",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "sale_id"],
            ["sale_clients.agency_id", "sale_clients.sale_id"],
            name="fk_client_invoice_sales_agency_sale",
            ondelete="RESTRICT",
        ),
        _users_fk("released_by_user_id", "fk_client_invoice_sales_agency_released_by"),
        CheckConstraint(
            "(released_at IS NULL) = (released_by_user_id IS NULL)", name="released_by_whom"
        ),
        CheckConstraint("(released_at IS NULL) = (released_reason IS NULL)", name="released_why"),
        CheckConstraint(
            "released_reason IS NULL OR " + _in_list("released_reason", INVOICE_RELEASE_REASONS),
            name="released_reason",
        ),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    invoice_id: Mapped[int] = mapped_column(BigIntType)
    sale_id: Mapped[int] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    released_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    released_by_user_id: Mapped[int | None] = mapped_column(BigIntType)
    released_reason: Mapped[str | None] = mapped_column(String(20))


# « May this sale change client? » and « is it on a live invoice? »: one live row per sale.
Index(
    "ix_client_invoice_sales_live_sale",
    ClientInvoiceSale.agency_id,
    ClientInvoiceSale.sale_id,
    unique=True,
    sqlite_where=ClientInvoiceSale.released_at.is_(None),
    postgresql_where=ClientInvoiceSale.released_at.is_(None),
)


class ClientCreditNoteRequest(Base):
    """Append-only: « Annuler par un avoir », with a reason. The accountant's waits for the
    manager (``client_credit_note_decisions``); the manager's counts at once. Once it counts, the
    credit note is issued (``client_credit_notes``) and the invoice's sales are released."""

    __tablename__ = "client_credit_note_requests"
    __table_args__ = (
        UniqueConstraint("agency_id", "id", name="uq_client_credit_note_requests_agency_id_id"),
        ForeignKeyConstraint(
            ["agency_id", "invoice_id"],
            ["client_invoices.agency_id", "client_invoices.id"],
            name="fk_client_credit_note_requests_agency_invoice",
            ondelete="RESTRICT",
        ),
        _users_fk("created_by_user_id", "fk_client_credit_note_requests_agency_created_by"),
        CheckConstraint(f"length(trim(reason)) >= {MIN_REASON_LENGTH}", name="reason_length"),
        CheckConstraint(REQUEST_KEY_CHECK, name="request_key_length"),
        Index("ix_client_credit_note_requests_agency_invoice", "agency_id", "invoice_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    invoice_id: Mapped[int] = mapped_column(BigIntType)
    reason: Mapped[str] = mapped_column(Text)
    needs_approval: Mapped[bool] = mapped_column(Boolean)
    created_by_user_id: Mapped[int] = mapped_column(BigIntType)
    request_key: Mapped[str | None] = mapped_column(String(MAX_REQUEST_KEY))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


Index(
    "ix_client_credit_note_requests_request_key",
    ClientCreditNoteRequest.agency_id,
    ClientCreditNoteRequest.request_key,
    unique=True,
    sqlite_where=ClientCreditNoteRequest.request_key.is_not(None),
    postgresql_where=ClientCreditNoteRequest.request_key.is_not(None),
)


class ClientCreditNoteDecision(Base):
    """Append-only: the manager's one decision on a credit note the accountant asked for (a
    rejection says why). Unique per request: decided once, never changed."""

    __tablename__ = "client_credit_note_decisions"
    __table_args__ = (
        UniqueConstraint("agency_id", "request_id", name="uq_client_credit_note_decisions_request"),
        ForeignKeyConstraint(
            ["agency_id", "request_id"],
            ["client_credit_note_requests.agency_id", "client_credit_note_requests.id"],
            name="fk_client_credit_note_decisions_agency_request",
            ondelete="RESTRICT",
        ),
        _users_fk("decided_by_user_id", "fk_client_credit_note_decisions_agency_decided_by"),
        CheckConstraint(_in_list("decision", CLIENT_DECISIONS), name="decision"),
        CheckConstraint(
            f"note IS NULL OR length(trim(note)) >= {MIN_REASON_LENGTH}", name="note_length"
        ),
        CheckConstraint(
            f"decision <> '{DECISION_REJECT}' OR note IS NOT NULL", name="reject_has_note"
        ),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    request_id: Mapped[int] = mapped_column(BigIntType)
    decision: Mapped[str] = mapped_column(String(8))
    decided_by_user_id: Mapped[int] = mapped_column(BigIntType)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


class ClientCreditNote(Base):
    """Append-only: a credit note (« avoir ») cancelling a whole invoice, issued when its request
    counts. One per invoice and per request. ``number`` is ``AV<yymm>-<seq>``, its own unbroken
    sequence per agency, given like the invoices'. It keeps its own copy of the client's details
    (those of the invoice) and of the agency's details as printed. It moves no balance: the
    debt comes from the sales, which the invoice no longer holds."""

    __tablename__ = "client_credit_notes"
    __table_args__ = (
        UniqueConstraint("agency_id", "seq", name="uq_client_credit_notes_agency_seq"),
        UniqueConstraint("agency_id", "number", name="uq_client_credit_notes_agency_number"),
        UniqueConstraint("agency_id", "invoice_id", name="uq_client_credit_notes_invoice"),
        UniqueConstraint("agency_id", "request_id", name="uq_client_credit_notes_request"),
        ForeignKeyConstraint(
            ["agency_id", "invoice_id"],
            ["client_invoices.agency_id", "client_invoices.id"],
            name="fk_client_credit_notes_agency_invoice",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["agency_id", "request_id"],
            ["client_credit_note_requests.agency_id", "client_credit_note_requests.id"],
            name="fk_client_credit_notes_agency_request",
            ondelete="RESTRICT",
        ),
        _users_fk("issued_by_user_id", "fk_client_credit_notes_agency_issued_by"),
        CheckConstraint("seq >= 1", name="seq_positive"),
        _number_check(CLIENT_CREDIT_NOTE_PREFIX),
        CheckConstraint("total > 0", name="total_positive"),
        CheckConstraint(f"issued_on >= '{CLIENT_DATE_FLOOR}'", name="issued_on_floor"),
        CheckConstraint(f"length(trim(reason)) >= {MIN_REASON_LENGTH}", name="reason_length"),
        CheckConstraint(
            f"length(trim(client_name)) BETWEEN 1 AND {MAX_CLIENT_NAME}", name="client_name_length"
        ),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    seq: Mapped[int] = mapped_column(Integer)
    number: Mapped[str] = mapped_column(String(24))
    invoice_id: Mapped[int] = mapped_column(BigIntType)
    request_id: Mapped[int] = mapped_column(BigIntType)
    issued_on: Mapped[date] = mapped_column(Date)
    total: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    reason: Mapped[str] = mapped_column(Text)
    client_name: Mapped[str] = mapped_column(String(MAX_CLIENT_NAME))
    client_phone: Mapped[str | None] = mapped_column(String(20))
    client_code: Mapped[str] = mapped_column(String(24))
    agency_block: Mapped[dict[str, Any]] = mapped_column(JSONType)
    issued_by_user_id: Mapped[int] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


# --- Phase G6: client opening balances (migration 0024) -------------------------------------

MAX_OPENING_NOTE = 200


class ClientOpeningBalance(Base):
    """Append-only: what a client still owed before the application started, typed once as one
    total (« Solde d'ouverture »): an amount and the day it stood (``as_of``), with an optional
    note; no invoice detail (decision 32). ``needs_approval``: the accountant entered it and it
    counts only once the manager approves it (``client_opening_balance_decisions``); the
    manager's own counts at once. A mistake is cancelled by the manager
    (``client_opening_balance_cancellations``), never edited. At most one live per client
    (pending or counted): checked by the service under the clients' lock (the state is in the
    other two tables, so no index can say it)."""

    __tablename__ = "client_opening_balances"
    __table_args__ = (
        UniqueConstraint("agency_id", "id", name="uq_client_opening_balances_agency_id_id"),
        ForeignKeyConstraint(
            ["agency_id", "client_id"],
            ["clients.agency_id", "clients.id"],
            name="fk_client_opening_balances_agency_client",
            ondelete="RESTRICT",
        ),
        _users_fk("created_by_user_id", "fk_client_opening_balances_agency_created_by"),
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint(f"as_of >= '{CLIENT_DATE_FLOOR}'", name="as_of_floor"),
        CheckConstraint(
            f"note IS NULL OR length(trim(note)) BETWEEN 1 AND {MAX_OPENING_NOTE}",
            name="note_length",
        ),
        CheckConstraint(REQUEST_KEY_CHECK, name="request_key_length"),
        Index("ix_client_opening_balances_agency_client", "agency_id", "client_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    client_id: Mapped[int] = mapped_column(BigIntType)
    as_of: Mapped[date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    note: Mapped[str | None] = mapped_column(Text)
    needs_approval: Mapped[bool] = mapped_column(Boolean)
    created_by_user_id: Mapped[int] = mapped_column(BigIntType)
    request_key: Mapped[str | None] = mapped_column(String(MAX_REQUEST_KEY))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


Index(
    "ix_client_opening_balances_request_key",
    ClientOpeningBalance.agency_id,
    ClientOpeningBalance.created_by_user_id,
    ClientOpeningBalance.request_key,
    unique=True,
    sqlite_where=ClientOpeningBalance.request_key.is_not(None),
    postgresql_where=ClientOpeningBalance.request_key.is_not(None),
)


class ClientOpeningBalanceDecision(Base):
    """Append-only: the manager's one decision on an opening balance the accountant entered (a
    refusal says why). Unique per opening balance: decided once, never changed."""

    __tablename__ = "client_opening_balance_decisions"
    __table_args__ = (
        UniqueConstraint(
            "agency_id", "opening_id", name="uq_client_opening_balance_decisions_opening"
        ),
        ForeignKeyConstraint(
            ["agency_id", "opening_id"],
            ["client_opening_balances.agency_id", "client_opening_balances.id"],
            name="fk_client_opening_balance_decisions_agency_opening",
            ondelete="RESTRICT",
        ),
        _users_fk("decided_by_user_id", "fk_client_opening_balance_decisions_agency_decided_by"),
        CheckConstraint(_in_list("decision", CLIENT_DECISIONS), name="decision"),
        # an approval's note may be short; a refusal says why in 5 characters at least
        CheckConstraint("note IS NULL OR length(trim(note)) >= 1", name="note_length"),
        CheckConstraint(
            f"decision <> '{DECISION_REJECT}' OR "
            f"(note IS NOT NULL AND length(trim(note)) >= {MIN_REASON_LENGTH})",
            name="reject_has_note",
        ),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    opening_id: Mapped[int] = mapped_column(BigIntType)
    decision: Mapped[str] = mapped_column(String(8))
    decided_by_user_id: Mapped[int] = mapped_column(BigIntType)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


class ClientOpeningBalanceCancellation(Base):
    """Append-only: the manager cancels an opening balance that counts, with a reason (a
    reversal: the opening balance row never changes). Once per opening balance."""

    __tablename__ = "client_opening_balance_cancellations"
    __table_args__ = (
        UniqueConstraint(
            "agency_id", "opening_id", name="uq_client_opening_balance_cancellations_opening"
        ),
        ForeignKeyConstraint(
            ["agency_id", "opening_id"],
            ["client_opening_balances.agency_id", "client_opening_balances.id"],
            name="fk_client_opening_balance_cancellations_agency_opening",
            ondelete="RESTRICT",
        ),
        _users_fk(
            "cancelled_by_user_id", "fk_client_opening_balance_cancellations_agency_cancelled_by"
        ),
        CheckConstraint(f"length(trim(reason)) >= {MIN_REASON_LENGTH}", name="reason_length"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    opening_id: Mapped[int] = mapped_column(BigIntType)
    reason: Mapped[str] = mapped_column(Text)
    cancelled_by_user_id: Mapped[int] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


# --- Phase I: the platform owner (migration 0026) ---------------------------------------------

OWNER_PAYMENT_METHODS = ("cash", "transfer", "mobile_money", "other")
MAX_OWNER_NOTE = 200
OWNER_DATE_FLOOR = "2020-01-01"


class PlatformOwner(Base):
    """The person who sells LYAM to the agencies: a platform account that belongs to no agency.
    Created by the ``create-owner`` command only (the application role cannot INSERT here); signs
    in at ``/owner/login``. Row-level security: the exact-phone lookup, then the owner's own row
    under the owner binding (``app.owner_id``)."""

    __tablename__ = "platform_owners"
    __table_args__ = (
        UniqueConstraint("phone", name="uq_platform_owners_phone"),
        CheckConstraint(PHONE_E164_CHECK, name="phone_e164"),
        CheckConstraint("length(trim(display_name)) BETWEEN 1 AND 100", name="display_name"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    phone: Mapped[str] = mapped_column(String(20))
    display_name: Mapped[str] = mapped_column(Text)
    password_hash: Mapped[str | None] = mapped_column(String(255))
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, onupdate=_now, server_default=func.now()
    )


class OwnerSession(Base):
    """A server-side session of the platform owner; only the sha256 of the cookie token."""

    __tablename__ = "owner_sessions"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_owner_sessions_token_hash"),
        CheckConstraint("length(token_hash) = 64", name="token_hash_length"),
        ForeignKeyConstraint(
            ["owner_id"],
            ["platform_owners.id"],
            name="fk_owner_sessions_owner",
            ondelete="RESTRICT",
        ),
        Index("ix_owner_sessions_owner", "owner_id"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    owner_id: Mapped[int] = mapped_column(BigIntType)
    token_hash: Mapped[str] = mapped_column(String(64))
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )
    idle_expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    absolute_expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class OwnerPayment(Base):
    """Append-only: a payment an agency made to the platform owner, recorded by hand (cash,
    transfer, mobile money: outside the application). A mistake is cancelled
    (``owner_payment_cancellations``), never edited or deleted. Readable under the owner binding
    only: no agency policy exists."""

    __tablename__ = "owner_payments"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint(
            "length(currency) = 3 AND upper(currency) = currency", name="currency_code"
        ),
        CheckConstraint(_in_list("method", OWNER_PAYMENT_METHODS), name="method"),
        CheckConstraint(f"paid_on >= '{OWNER_DATE_FLOOR}'", name="paid_on_floor"),
        CheckConstraint(
            "(period_from IS NULL AND period_to IS NULL) OR "
            "(period_from IS NOT NULL AND period_to IS NOT NULL AND period_from <= period_to)",
            name="period",
        ),
        CheckConstraint(
            f"note IS NULL OR length(trim(note)) BETWEEN 1 AND {MAX_OWNER_NOTE}",
            name="note_length",
        ),
        CheckConstraint(REQUEST_KEY_CHECK, name="request_key_length"),
        ForeignKeyConstraint(
            ["recorded_by_owner_id"],
            ["platform_owners.id"],
            name="fk_owner_payments_recorded_by",
            ondelete="RESTRICT",
        ),
        Index("ix_owner_payments_agency_paid_on", "agency_id", "paid_on"),
        Index("ix_owner_payments_paid_on", "paid_on"),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    agency_id: Mapped[int] = mapped_column(ForeignKey("agencies.id", ondelete="RESTRICT"))
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    currency: Mapped[str] = mapped_column(String(3))
    paid_on: Mapped[date] = mapped_column(Date)
    method: Mapped[str] = mapped_column(String(16))
    period_from: Mapped[date | None] = mapped_column(Date)
    period_to: Mapped[date | None] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(Text)
    recorded_by_owner_id: Mapped[int] = mapped_column(BigIntType)
    request_key: Mapped[str | None] = mapped_column(String(MAX_REQUEST_KEY))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )


Index(
    "ix_owner_payments_request_key",
    OwnerPayment.recorded_by_owner_id,
    OwnerPayment.request_key,
    unique=True,
    sqlite_where=OwnerPayment.request_key.is_not(None),
    postgresql_where=OwnerPayment.request_key.is_not(None),
)


class OwnerPaymentCancellation(Base):
    """Append-only: the owner cancels a payment recorded by mistake, with a reason; once per
    payment (the payment row itself never changes)."""

    __tablename__ = "owner_payment_cancellations"
    __table_args__ = (
        UniqueConstraint("payment_id", name="uq_owner_payment_cancellations_payment"),
        CheckConstraint(f"length(trim(reason)) >= {MIN_REASON_LENGTH}", name="reason_length"),
        ForeignKeyConstraint(
            ["payment_id"],
            ["owner_payments.id"],
            name="fk_owner_payment_cancellations_payment",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["cancelled_by_owner_id"],
            ["platform_owners.id"],
            name="fk_owner_payment_cancellations_cancelled_by",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True)
    payment_id: Mapped[int] = mapped_column(BigIntType)
    reason: Mapped[str] = mapped_column(Text)
    cancelled_by_owner_id: Mapped[int] = mapped_column(BigIntType)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=_now, server_default=func.now()
    )

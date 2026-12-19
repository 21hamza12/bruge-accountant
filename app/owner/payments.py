"""Payments agencies make to the platform owner, recorded by hand (phase I; decision of the owner,
18 Dec 2026: agencies pay outside the application, in cash, by transfer or by mobile money; no
card processing, no automatic monthly fee).

**Append-only** (the pattern of ``app.client_openings``): a payment is never edited or deleted.
A wrong one is cancelled by a second row (``owner_payment_cancellations``: who, when, why),
once. Triggers on both databases and the missing UPDATE and DELETE policies and grants hold the
rule below this module.

**Double submits.** The form's ``request_key`` is stored on the payment with its author (unique
per owner and key): the same form posted again returns the payment already stored; the key
reused with other values is refused. A cancellation posted again by the same owner with the same
reason returns the first.

**Totals** are per currency, never added across currencies, and count only payments that are not
cancelled. Every write is audited with no agency (ids, amounts, dates; never the note or the
reason). Functions never commit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import audit, money
from app.errors import UserError
from app.models import (
    MAX_OWNER_NOTE,
    MAX_REQUEST_KEY,
    MIN_REASON_LENGTH,
    OWNER_DATE_FLOOR,
    OWNER_PAYMENT_METHODS,
    Agency,
    OwnerPayment,
    OwnerPaymentCancellation,
    PlatformOwner,
)
from app.parsing.amadeus import clean_text

METHOD_LABELS = {
    "cash": "Espèces",
    "transfer": "Virement",
    "mobile_money": "Mobile money",
    "other": "Autre",
}

LIST_LIMIT = 500  # rows shown on one page; the totals always count every row of the filter

BAD_REQUEST_KEY = "Ce formulaire n'est plus valable : rechargez la page et recommencez."
KEY_USED_ELSEWHERE = "Ce formulaire a déjà servi pour une autre agence : rechargez la page."
KEY_REUSED = (
    "Ce formulaire a déjà été enregistré avec d'autres valeurs : rechargez la page et recommencez."
)
ZERO_AMOUNT = "Le montant doit être supérieur à zéro."
BAD_CURRENCY = "La devise doit être un code de trois lettres, par exemple MRU ou EUR."
BAD_METHOD = "Choisissez un moyen de paiement."
BAD_DATE = "Cette date n'est pas valide (AAAA-MM-JJ)."
FUTURE_DATE = "La date du paiement ne peut pas être dans le futur."
TOO_OLD = "Cette date est trop ancienne."
HALF_PERIOD = "Indiquez les deux dates de la période couverte, ou aucune."
PERIOD_ORDER = "La période couverte doit commencer avant de finir."
NOTE_TOO_LONG = f"La note ne peut pas dépasser {MAX_OWNER_NOTE} caractères."
REASON_TOO_SHORT = f"Indiquez la raison de l'annulation ({MIN_REASON_LENGTH} caractères au moins)."
ALREADY_CANCELLED = "Ce paiement est déjà annulé."
NOT_FOUND = "Introuvable."

_REQUEST_KEY = re.compile(rf"[A-Za-z0-9_-]{{16,{MAX_REQUEST_KEY}}}", re.ASCII)
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
_CURRENCY = re.compile(r"[A-Z]{3}", re.ASCII)
_FLOOR = date.fromisoformat(OWNER_DATE_FLOOR)
MAX_REASON_LENGTH = 500


class OwnerError(UserError):
    """A mistake the owner can correct; ``str(error)`` is a French message."""


class OwnerNotFound(OwnerError):
    """No such agency or payment (a 404)."""


class OwnerConflict(OwnerError):
    """The state does not allow it (a 409)."""


@dataclass(frozen=True)
class Written:
    row: OwnerPayment | OwnerPaymentCancellation
    created: bool


@dataclass(frozen=True)
class CurrencyTotal:
    currency: str
    total: Decimal
    count: int


@dataclass(frozen=True)
class PaymentView:
    row: OwnerPayment
    agency_name: str
    agency_slug: str
    cancellation: OwnerPaymentCancellation | None

    @property
    def cancelled(self) -> bool:
        return self.cancellation is not None

    @property
    def method_label(self) -> str:
        return METHOD_LABELS.get(self.row.method, self.row.method)


# --- parsing what was typed -------------------------------------------------------------------


def check_request_key(raw: object) -> str:
    if not isinstance(raw, str) or _REQUEST_KEY.fullmatch(raw) is None:
        raise OwnerError(BAD_REQUEST_KEY)
    return raw


def parse_date(raw: object) -> date | None:
    """A posted ``AAAA-MM-JJ`` date, or None for an empty field."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if not isinstance(raw, str) or _ISO_DATE.fullmatch(raw.strip()) is None:
        raise OwnerError(BAD_DATE)
    try:
        day = date.fromisoformat(raw.strip())
    except ValueError:
        raise OwnerError(BAD_DATE) from None
    if day < _FLOOR:
        raise OwnerError(TOO_OLD)
    return day


def _amount(raw: str) -> Decimal:
    try:
        value = money.parse_amount(raw)
    except money.MoneyError as exc:
        raise OwnerError(str(exc)) from None
    if value <= 0:
        raise OwnerError(ZERO_AMOUNT)
    return value


def _currency(raw: str, default: str) -> str:
    text = (raw or "").strip().upper()
    if not text:
        return default
    if _CURRENCY.fullmatch(text) is None:
        raise OwnerError(BAD_CURRENCY)
    return text


def _text(raw: str) -> str:
    return " ".join(clean_text(raw if isinstance(raw, str) else "").split())


def _note(raw: str) -> str | None:
    text = _text(raw)
    if not text:
        return None
    if len(text) > MAX_OWNER_NOTE:
        raise OwnerError(NOTE_TOO_LONG)
    return text


def _period(raw_from: str, raw_to: str) -> tuple[date | None, date | None]:
    start, end = parse_date(raw_from), parse_date(raw_to)
    if (start is None) != (end is None):
        raise OwnerError(HALF_PERIOD)
    if start is not None and end is not None and start > end:
        raise OwnerError(PERIOD_ORDER)
    return start, end


def _paid_on(raw: str, today: date) -> date:
    day = parse_date(raw)
    if day is None:
        return today
    if day > today:
        raise OwnerError(FUTURE_DATE)
    return day


# --- writing ----------------------------------------------------------------------------------


def _agency(db: Session, agency_id: int) -> Agency:
    agency = db.scalars(select(Agency).where(Agency.id == agency_id)).one_or_none()
    if agency is None:
        raise OwnerNotFound(NOT_FOUND)
    return agency


def _by_key(db: Session, owner_id: int, key: str) -> OwnerPayment | None:
    return db.scalars(
        select(OwnerPayment)
        .where(OwnerPayment.recorded_by_owner_id == owner_id, OwnerPayment.request_key == key)
        .execution_options(populate_existing=True)
    ).one_or_none()


def record_payment(
    db: Session,
    owner: PlatformOwner,
    agency_id: int,
    *,
    amount: str,
    currency: str = "",
    paid_on: str = "",
    method: str,
    period_from: str = "",
    period_to: str = "",
    note: str = "",
    request_key: str,
    now: datetime,
    ip: str | None = None,
) -> Written:
    """Record a payment ``agency_id`` made to the owner. The currency defaults to the agency's,
    the date to today. The same form posted twice returns the payment already stored."""
    key = check_request_key(request_key)
    agency = _agency(db, agency_id)
    value = _amount(amount)
    code = _currency(currency, agency.currency)
    if method not in OWNER_PAYMENT_METHODS:
        raise OwnerError(BAD_METHOD)
    day = _paid_on(paid_on, now.date())
    start, end = _period(period_from, period_to)
    clean = _note(note)
    wanted = (value, code, day, method, start, end, clean)

    def existing() -> Written | None:
        row = _by_key(db, owner.id, key)
        if row is None:
            return None
        if row.agency_id != agency.id:
            raise OwnerConflict(KEY_USED_ELSEWHERE)
        stored = (
            row.amount, row.currency, row.paid_on, row.method, row.period_from, row.period_to,
            row.note,
        )  # fmt: skip
        if stored != wanted:
            raise OwnerConflict(KEY_REUSED)
        return Written(row, False)

    found = existing()
    if found is not None:
        return found
    row = OwnerPayment(
        agency_id=agency.id, amount=value, currency=code, paid_on=day, method=method,
        period_from=start, period_to=end, note=clean, recorded_by_owner_id=owner.id,
        request_key=key, created_at=now,
    )  # fmt: skip
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        found = existing()  # a double submit that raced the first one
        if found is not None:
            return found
        raise
    audit.record(
        db,
        audit.OWNER_PAYMENT_RECORDED,
        ip=ip,
        details={
            "owner_id": owner.id, "agency_id": agency.id, "payment_id": row.id,
            "amount": str(value), "currency": code, "paid_on": day.isoformat(), "method": method,
        },
        now=now,
    )  # fmt: skip
    return Written(row, True)


def _cancellation(db: Session, payment_id: int) -> OwnerPaymentCancellation | None:
    return db.scalars(
        select(OwnerPaymentCancellation)
        .where(OwnerPaymentCancellation.payment_id == payment_id)
        .execution_options(populate_existing=True)
    ).one_or_none()


def cancel_payment(
    db: Session,
    owner: PlatformOwner,
    agency_id: int,
    payment_id: int,
    *,
    reason: str,
    now: datetime,
    ip: str | None = None,
) -> Written:
    """Cancel a payment of ``agency_id`` recorded by mistake, with a reason (once). The same
    cancellation posted again by the same owner returns the first; any other is refused."""
    payment = db.scalars(
        select(OwnerPayment).where(
            OwnerPayment.id == payment_id, OwnerPayment.agency_id == agency_id
        )
    ).one_or_none()
    if payment is None:
        raise OwnerNotFound(NOT_FOUND)
    why = _text(reason)
    if len(why) < MIN_REASON_LENGTH or len(why) > MAX_REASON_LENGTH:
        raise OwnerError(REASON_TOO_SHORT)

    def existing() -> Written | None:
        row = _cancellation(db, payment.id)
        if row is None:
            return None
        if row.cancelled_by_owner_id == owner.id and row.reason == why:
            return Written(row, False)
        raise OwnerConflict(ALREADY_CANCELLED)

    found = existing()
    if found is not None:
        return found
    row = OwnerPaymentCancellation(
        payment_id=payment.id, reason=why, cancelled_by_owner_id=owner.id, created_at=now
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        found = existing()
        if found is not None:
            return found
        raise
    audit.record(
        db,
        audit.OWNER_PAYMENT_CANCELLED,
        ip=ip,
        details={
            "owner_id": owner.id, "agency_id": agency_id, "payment_id": payment.id,
            "cancellation_id": row.id, "amount": str(payment.amount),
            "currency": payment.currency,
        },
        now=now,
    )  # fmt: skip
    return Written(row, True)


# --- reading ----------------------------------------------------------------------------------


def _filters(
    agency_id: int | None, date_from: date | None, date_to: date | None
) -> list[ColumnElement[bool]]:
    found: list[ColumnElement[bool]] = []
    if agency_id is not None:
        found.append(OwnerPayment.agency_id == agency_id)
    if date_from is not None:
        found.append(OwnerPayment.paid_on >= date_from)
    if date_to is not None:
        found.append(OwnerPayment.paid_on <= date_to)
    return found


def list_payments(
    db: Session,
    *,
    agency_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    limit: int = LIST_LIMIT,
) -> list[PaymentView]:
    """Payments, newest first, with their agency's name and their cancellation: one statement."""
    statement = (
        select(OwnerPayment, Agency.name, Agency.slug, OwnerPaymentCancellation)
        .join(Agency, Agency.id == OwnerPayment.agency_id)
        .outerjoin(OwnerPaymentCancellation, OwnerPaymentCancellation.payment_id == OwnerPayment.id)
        .where(*_filters(agency_id, date_from, date_to))
        .order_by(OwnerPayment.paid_on.desc(), OwnerPayment.id.desc())
        .limit(limit)
    )
    return [
        PaymentView(payment, name, slug, cancellation)
        for payment, name, slug, cancellation in db.execute(statement)
    ]


def totals(
    db: Session,
    *,
    agency_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[CurrencyTotal]:
    """What was paid and not cancelled, per currency (one statement)."""
    statement = (
        select(OwnerPayment.currency, func.sum(OwnerPayment.amount), func.count(OwnerPayment.id))
        .outerjoin(OwnerPaymentCancellation, OwnerPaymentCancellation.payment_id == OwnerPayment.id)
        .where(OwnerPaymentCancellation.id.is_(None), *_filters(agency_id, date_from, date_to))
        .group_by(OwnerPayment.currency)
        .order_by(OwnerPayment.currency)
    )
    return [
        CurrencyTotal(str(code), Decimal(total or 0), int(count))
        for code, total, count in db.execute(statement)
    ]


def totals_by_agency(db: Session, agency_id: int | None = None) -> dict[int, list[CurrencyTotal]]:
    """Per agency and currency, what was paid and not cancelled (one grouped statement)."""
    statement = (
        select(
            OwnerPayment.agency_id,
            OwnerPayment.currency,
            func.sum(OwnerPayment.amount),
            func.count(OwnerPayment.id),
        )
        .outerjoin(OwnerPaymentCancellation, OwnerPaymentCancellation.payment_id == OwnerPayment.id)
        .where(OwnerPaymentCancellation.id.is_(None))
        .group_by(OwnerPayment.agency_id, OwnerPayment.currency)
        .order_by(OwnerPayment.agency_id, OwnerPayment.currency)
    )
    if agency_id is not None:
        statement = statement.where(OwnerPayment.agency_id == agency_id)
    out: dict[int, list[CurrencyTotal]] = {}
    for agency, code, total, count in db.execute(statement):
        out.setdefault(int(agency), []).append(
            CurrencyTotal(str(code), Decimal(total or 0), int(count))
        )
    return out


def last_by_agency(db: Session, agency_id: int | None = None) -> dict[int, OwnerPayment]:
    """Each agency's latest payment that is not cancelled (by date paid, then entry): one
    statement with a window function."""
    rank = (
        func.row_number()
        .over(
            partition_by=OwnerPayment.agency_id,
            order_by=(OwnerPayment.paid_on.desc(), OwnerPayment.id.desc()),
        )
        .label("rank")
    )
    ranked = (
        select(OwnerPayment.id.label("payment_id"), rank)
        .outerjoin(OwnerPaymentCancellation, OwnerPaymentCancellation.payment_id == OwnerPayment.id)
        .where(OwnerPaymentCancellation.id.is_(None))
    )
    if agency_id is not None:
        ranked = ranked.where(OwnerPayment.agency_id == agency_id)
    inner = ranked.subquery()
    rows = db.scalars(
        select(OwnerPayment)
        .join(inner, inner.c.payment_id == OwnerPayment.id)
        .where(inner.c.rank == 1)
    )
    return {row.agency_id: row for row in rows}

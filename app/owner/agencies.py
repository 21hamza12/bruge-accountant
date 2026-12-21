"""The agencies as the platform owner sees them (phase I): metadata, counts and dates, plus the
name and phone of an agency's managers who never chose a password.

**What is read across agencies**, under the owner binding and the SELECT-only owner policies of
migration 0026, and nothing else:

* ``agencies``: name, slug, currency, direct-sale label, created, suspended;
* ``users``: how many active accounts each agency has (a count; no phone, name or hash), and on
  one agency's page the id, name, phone and role of its active managers without a password
  (``pending_managers``: those four columns only, never a hash or a token);
* ``user_sessions``: the latest ``last_seen_at`` of each agency (a date; no token).

The overview is one grouped statement each, whatever the number of agencies. No sale, ticket,
client, partner, invoice or amount of an agency's business is read here
(tests/test_owner_guards.py). The id of a pending manager's latest temporary password is read
through that agency's own binding (the admin path, the binding put back at once).

**Adding an agency** reuses ``repository.add_agency_with_manager`` (the bootstrap of the CLI) and
the temporary-password flow of the staff pages (``temp_passwords.issue_temporary_password``): the
manager has no password, gets a temporary one shown once, valid 30 minutes, usable once, and must
choose a new one at the first sign-in. For that one transaction the session is bound to the new
agency (``rebind_tenant``, the admin path), so the rows go through the tenant's own policies;
the binding is dropped again at the end, success or not.

**A manager who never chose a password** (the first temporary password expired after 30
minutes, or a double click lost the page that showed it) gets a new one from the agency's page:
the same ``issue_temporary_password``, only for an active manager with no password yet (an
account in use is reset with the ``reset-password`` command, as before). The form carries the id
of the latest temporary password it saw (the staff pages' replay guard): a reload or a second
click issues nothing and leaves the password just shown valid.

**Suspending** sets ``agencies.suspended_at`` (only the owner binding may UPDATE an agency):
from then on its users cannot sign in and their sessions stop resolving (``app.auth``). It takes
two steps on the pages (a confirmation that says how many accounts are locked out) and a reason of
5 to 200 characters, kept in the audit event's details. Reactivating clears it, in one click.
Both are idempotent and audited. Functions commit only where said.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select, true
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import audit, permissions, repository
from app.accounts import AccountError, clean_display_name, is_unique_violation
from app.auth import temp_passwords
from app.auth.phone import InvalidPhoneError, mask_phone, normalize_phone
from app.direct_label import BAD_LABEL, clean_label
from app.models import (
    Agency,
    OwnerPayment,
    PlatformOwner,
    TemporaryPassword,
    User,
    UserSession,
)
from app.owner.payments import (
    CurrencyTotal,
    OwnerError,
    OwnerNotFound,
    last_by_agency,
    totals_by_agency,
)
from app.parsing.amadeus import clean_text
from app.tenancy import bound_tenant, rebind_tenant, restore_binding, unbind_tenant

# The same rule as the CLI's (app/cli.py: _SLUG_RE); tests/test_owner_agencies.py keeps them equal.
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
CURRENCY_RE = re.compile(r"[A-Z]{3}", re.ASCII)
MAX_AGENCY_NAME = 200
DEFAULT_CURRENCY = "MRU"
MIN_SUSPEND_REASON = 5
MAX_SUSPEND_REASON = 200

BAD_SLUG = (
    "L'identifiant doit contenir de 1 à 63 lettres minuscules, chiffres ou tirets, et commencer "
    "par une lettre ou un chiffre."
)
BAD_NAME = f"Le nom de l'agence est obligatoire ({MAX_AGENCY_NAME} caractères au maximum)."
BAD_CURRENCY = "La devise doit être un code de trois lettres, par exemple MRU."
SLUG_TAKEN = "Une agence utilise déjà cet identifiant."
PHONE_TAKEN = "Un compte utilise déjà ce numéro de téléphone."
BAD_SUSPEND_REASON = (
    f"Indiquez la raison de la suspension ({MIN_SUSPEND_REASON} à {MAX_SUSPEND_REASON} caractères)."
)
TAKEN = "L'identifiant de l'agence ou le numéro du responsable est déjà utilisé."
ALREADY_ISSUED = (
    "Un mot de passe temporaire a déjà été émis pour ce responsable depuis l'affichage de cette "
    "page. Le dernier mot de passe affiché reste valable ; rouvrez la page pour en émettre un "
    "nouveau si nécessaire."
)


@dataclass(frozen=True)
class AgencyRow:
    agency: Agency
    staff: int  # active accounts
    last_activity: datetime | None  # the latest activity of any of its sessions
    last_payment: OwnerPayment | None = None  # the latest payment that counts
    totals: list[CurrencyTotal] = field(default_factory=list)


@dataclass(frozen=True)
class CreatedAgency:
    agency_id: int
    user_id: int
    phone: str
    manager_name: str
    # Shown once, in the response of the POST that created it; never logged or stored in clear.
    temporary_password: str = field(repr=False)


def overview(db: Session, agency_id: int | None = None) -> list[AgencyRow]:
    """Every agency (or one) with its counts, dates and payments. Five statements in all."""
    agencies_q = select(Agency).order_by(Agency.name, Agency.id)
    staff_q = (
        select(User.agency_id, func.count(User.id))
        .where(User.is_active.is_(true()))
        .group_by(User.agency_id)
    )
    seen_q = select(UserSession.agency_id, func.max(UserSession.last_seen_at)).group_by(
        UserSession.agency_id
    )
    if agency_id is not None:
        agencies_q = agencies_q.where(Agency.id == agency_id)
        staff_q = staff_q.where(User.agency_id == agency_id)
        seen_q = seen_q.where(UserSession.agency_id == agency_id)
    agencies = list(db.scalars(agencies_q))
    if not agencies:
        return []
    staff = {int(a): int(n) for a, n in db.execute(staff_q)}
    seen = {int(a): when for a, when in db.execute(seen_q)}
    paid = totals_by_agency(db, agency_id)
    last = last_by_agency(db, agency_id)
    return [
        AgencyRow(
            agency=a,
            staff=staff.get(a.id, 0),
            last_activity=seen.get(a.id),
            last_payment=last.get(a.id),
            totals=paid.get(a.id, []),
        )
        for a in agencies
    ]


def all_agencies(db: Session) -> list[Agency]:
    """Every agency, by name (the filter of the payments page): one statement."""
    return list(db.scalars(select(Agency).order_by(Agency.name, Agency.id)))


def get_agency_row(db: Session, agency_id: int) -> AgencyRow:
    rows = overview(db, agency_id)
    if not rows:
        raise OwnerNotFound("Introuvable.")
    return rows[0]


def counts(rows: list[AgencyRow]) -> tuple[int, int]:
    """(active, suspended) agencies."""
    suspended = sum(1 for row in rows if row.agency.is_suspended)
    return len(rows) - suspended, suspended


def _clean_name(raw: str) -> str:
    name = " ".join((raw or "").split())
    if not name or len(name) > MAX_AGENCY_NAME:
        raise OwnerError(BAD_NAME)
    return name


def create_agency(
    db: Session,
    owner: PlatformOwner,
    *,
    slug: str,
    name: str,
    currency: str,
    direct_label: str,
    manager_name: str,
    manager_phone: str,
    now: datetime,
    ip: str | None = None,
) -> CreatedAgency:
    """Add an agency and its first manager, and issue the manager's first temporary password.
    Commits (all or nothing); raises :class:`OwnerError` with a French message otherwise."""
    slug = (slug or "").strip()
    if SLUG_RE.match(slug) is None:
        raise OwnerError(BAD_SLUG)
    clean = _clean_name(name)
    code = (currency or "").strip().upper() or DEFAULT_CURRENCY
    if CURRENCY_RE.fullmatch(code) is None:
        raise OwnerError(BAD_CURRENCY)
    label = clean_label(direct_label)
    if label is None:
        raise OwnerError(BAD_LABEL)
    try:
        manager = clean_display_name(manager_name or "")
    except AccountError as exc:
        raise OwnerError(str(exc)) from None
    try:
        phone = normalize_phone(manager_phone or "")
    except InvalidPhoneError as exc:
        raise OwnerError(str(exc)) from None

    previous = bound_tenant(db)
    try:
        created = repository.add_agency_with_manager(
            db,
            slug,
            clean,
            phone,
            manager,
            None,
            operator=f"owner:{owner.id}",
            currency=code,
            direct_label=label,
        )
        user = db.scalars(
            select(User).where(User.agency_id == created.agency_id, User.id == created.user_id)
        ).one()
        plaintext = temp_passwords.issue_temporary_password(
            db,
            user,
            now,
            actor_user_id=None,
            ip=ip,
            audit_details={"via": "owner", "owner_id": owner.id},
        )
        audit.record(
            db,
            audit.OWNER_AGENCY_CREATED,
            ip=ip,
            details={
                "owner_id": owner.id,
                "agency_id": created.agency_id,
                "agency_slug": slug,
                "manager_user_id": created.user_id,
                "phone": mask_phone(phone),
            },
            now=now,
        )
        db.commit()
    except repository.AlreadyExistsError as exc:
        _abandon(db, previous)
        raise OwnerError(SLUG_TAKEN if exc.what == "slug" else PHONE_TAKEN) from None
    except IntegrityError as exc:
        _abandon(db, previous)
        if not is_unique_violation(exc):
            raise
        raise OwnerError(TAKEN) from None  # lost a race against the same slug or phone
    except Exception:
        _abandon(db, previous)
        raise
    restore_binding(db, previous)  # back to the owner's own binding only
    return CreatedAgency(created.agency_id, created.user_id, phone, manager, plaintext)


def _abandon(db: Session, previous: int | None) -> None:
    restore_binding(db, previous)
    db.rollback()


def _locked_agency(db: Session, agency_id: int) -> Agency:
    agency = db.scalars(
        select(Agency).where(Agency.id == agency_id).with_for_update()
    ).one_or_none()
    if agency is None:
        raise OwnerNotFound("Introuvable.")
    return agency


def clean_suspend_reason(raw: str) -> str:
    """The reason of a suspension, spaces folded; ``OwnerError`` unless 5 to 200 characters."""
    reason = " ".join(clean_text(raw if isinstance(raw, str) else "").split())
    if not MIN_SUSPEND_REASON <= len(reason) <= MAX_SUSPEND_REASON:
        raise OwnerError(BAD_SUSPEND_REASON)
    return reason


def suspend(
    db: Session,
    owner: PlatformOwner,
    agency_id: int,
    *,
    reason: str,
    now: datetime,
    ip: str | None = None,
) -> bool:
    """Suspend the agency, with the owner's reason (5 to 200 characters, kept in the audit
    event's details); False when it already was (nothing changes). The reason is checked before
    anything is read. The caller commits."""
    why = clean_suspend_reason(reason)
    agency = _locked_agency(db, agency_id)
    if agency.suspended_at is not None:
        return False
    agency.suspended_at = now
    db.flush()
    audit.record(
        db,
        audit.OWNER_AGENCY_SUSPENDED,
        ip=ip,
        details={"owner_id": owner.id, "agency_id": agency.id, "reason": why},
        now=now,
    )
    return True


def reactivate(
    db: Session, owner: PlatformOwner, agency_id: int, *, now: datetime, ip: str | None = None
) -> bool:
    """Reactivate the agency; False when it was active (nothing changes). The caller commits."""
    agency = _locked_agency(db, agency_id)
    if agency.suspended_at is None:
        return False
    agency.suspended_at = None
    db.flush()
    audit.record(
        db,
        audit.OWNER_AGENCY_REACTIVATED,
        ip=ip,
        details={"owner_id": owner.id, "agency_id": agency.id},
        now=now,
    )
    return True


def total_paid(rows: list[AgencyRow]) -> list[CurrencyTotal]:
    """The grand totals per currency, from the rows already read (no statement)."""
    sums: dict[str, tuple[Decimal, int]] = {}
    for row in rows:
        for t in row.totals:
            total, count = sums.get(t.currency, (Decimal(0), 0))
            sums[t.currency] = (total + t.total, count + t.count)
    return [CurrencyTotal(code, total, count) for code, (total, count) in sorted(sums.items())]


@dataclass(frozen=True)
class PendingManager:
    """A manager of the agency who has not chosen a password yet (only a temporary one)."""

    user_id: int
    display_name: str
    phone: str
    # ``temp_passwords.latest_id`` when the page was drawn: the re-issue form carries it, and the
    # POST issues a password only while it is still the latest (a reload or a double click is
    # refused instead of retiring the password just shown).
    latest_temp_id: int = 0


def pending_managers(db: Session, agency_id: int) -> list[PendingManager]:
    """The agency's active managers without a password: who may get a new temporary password
    from the owner's page. Reads the id, name, phone and role of those users (owner binding)
    and, for them only, the id of their latest temporary password (two statements; never a
    password hash or a token)."""
    rows = db.execute(
        select(User.id, User.display_name, User.phone, User.role)
        .where(
            User.agency_id == agency_id,
            User.is_active.is_(true()),
            User.password_hash.is_(None),
            User.role.in_(sorted(permissions.OWNER_MANAGED_PASSWORD_ROLES)),
        )
        .order_by(User.id)
    ).all()
    if not rows:
        return []
    latest = _latest_temp_ids(db, agency_id, [int(r.id) for r in rows])
    return [
        PendingManager(int(r.id), r.display_name or "", r.phone, latest.get(int(r.id), 0))
        for r in rows
    ]


def _latest_temp_ids(db: Session, agency_id: int, user_ids: list[int]) -> dict[int, int]:
    """``temp_passwords.latest_id`` for several users of one agency, in one statement. The
    temporary passwords have no owner policy: they are read through the tenant (the admin path,
    like ``reissue_manager_password``), and the binding is put back at once, in the open
    transaction too, so nothing after this reads as the agency."""
    previous = bound_tenant(db)
    rebind_tenant(db, agency_id)
    try:
        found = db.execute(
            select(TemporaryPassword.user_id, func.max(TemporaryPassword.id))
            .where(
                TemporaryPassword.agency_id == agency_id,
                TemporaryPassword.user_id.in_(user_ids),
            )
            .group_by(TemporaryPassword.user_id)
        ).all()
    finally:
        if previous is None:
            unbind_tenant(db)
        else:
            rebind_tenant(db, previous)
    return {int(user_id): int(latest or 0) for user_id, latest in found}


class OwnerReplay(OwnerError):
    """The page that asked for a new temporary password is out of date (a reload, a double
    click): nothing was issued."""


def reissue_manager_password(
    db: Session,
    owner: PlatformOwner,
    agency_id: int,
    user_id: int,
    *,
    expected_temp_id: str,
    now: datetime,
    ip: str | None = None,
) -> CreatedAgency:
    """A new temporary password for a manager of ``agency_id`` who has no password yet. Commits;
    :class:`OwnerNotFound` for any other account (an account in use is reset with the CLI);
    :class:`OwnerReplay`, issuing nothing, when ``expected_temp_id`` (from the page) is no longer
    the user's latest temporary password (``temp_passwords.latest_id``, the staff pages' guard)."""
    if db.scalar(select(Agency.id).where(Agency.id == agency_id)) is None:
        raise OwnerNotFound("Introuvable.")
    previous = bound_tenant(db)
    try:
        rebind_tenant(db, agency_id)  # the admin path: the user rows go through the tenant
        user = db.scalars(
            select(User).where(User.agency_id == agency_id, User.id == user_id).with_for_update()
        ).one_or_none()
        if (
            user is None
            or not user.is_active
            or user.password_hash is not None
            or not permissions.has_owner_managed_password(user)
        ):
            raise OwnerNotFound("Introuvable.")
        if expected_temp_id != str(temp_passwords.latest_id(db, user)):
            raise OwnerReplay(ALREADY_ISSUED)
        plaintext = temp_passwords.issue_temporary_password(
            db,
            user,
            now,
            actor_user_id=None,
            ip=ip,
            audit_details={"via": "owner", "owner_id": owner.id},
        )
        audit.record(
            db,
            audit.OWNER_MANAGER_PASSWORD_ISSUED,
            ip=ip,
            details={"owner_id": owner.id, "agency_id": agency_id, "user_id": user.id},
            now=now,
        )
        result = CreatedAgency(agency_id, user.id, user.phone, user.display_name or "", plaintext)
        db.commit()
    except Exception:
        _abandon(db, previous)
        raise
    restore_binding(db, previous)
    return result

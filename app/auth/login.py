"""Checking a phone and a password.

Every way to fail costs one Argon2 verification (``verify_password`` spends the dummy
verification when there is nothing to compare with), so response time does not tell an attacker
whether a phone exists, is deactivated, or has no password yet. The caller shows one generic
message; the internal ``reason`` goes to the audit event only.

Order inside ``authenticate`` (the route has already passed CSRF and the rate limits):

1. the exact-phone lookup (the narrow ``login_lookup`` policy; nothing is bound yet),
2. only when a user was found is the tenant bound to the user's agency; a deactivated user or
   a user of an agency the platform owner suspended (phase I) fails here, at the same cost,
3. the transaction is ended (``commit``), so no database connection is held while Argon2 runs
   (about 45 ms and 19 MiB per verification; a login flood must not pin the connection pool),
4. the password is verified,
5. a new transaction starts for what follows (``after_begin`` re-applies the tenant binding).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import temp_passwords
from app.auth.passwords import hash_password, needs_rehash, verify_dummy, verify_password
from app.models import Agency, User
from app.tenancy import bind_tenant, lookup_scope

REASON_INVALID_PHONE = "invalid_phone"
REASON_UNKNOWN_PHONE = "unknown_phone"
REASON_INACTIVE = "inactive"
REASON_AGENCY_SUSPENDED = "agency_suspended"
REASON_NO_CREDENTIALS = "no_credentials"
REASON_BAD_PASSWORD = "bad_password"  # noqa: S105 - an internal reason code, not a secret
REASON_TEMP_UNUSABLE = "temp_password_expired_or_used"  # noqa: S105 - a reason code


@dataclass(frozen=True)
class LoginResult:
    """``reason`` is None exactly when the login succeeded. ``user`` is set whenever the phone
    belongs to an account, even for a failure (the audit event records the agency)."""

    user: User | None
    reason: str | None

    @property
    def ok(self) -> bool:
        return self.reason is None and self.user is not None


def _fail(reason: str, user: User | None = None) -> LoginResult:
    return LoginResult(user, reason)


def find_user_by_phone(db: Session, phone: str) -> User | None:
    lookup_scope(db, "app.login_phone", phone)
    return db.scalars(select(User).where(User.phone == phone)).one_or_none()


def agency_is_suspended(db: Session, agency_id: int) -> bool:
    """The platform owner suspended this agency (phase I). Read under the agency's own binding."""
    suspended = db.scalar(select(Agency.suspended_at).where(Agency.id == agency_id))
    return suspended is not None


def authenticate(db: Session, phone: str | None, password: str, now: datetime) -> LoginResult:
    """``phone`` is the E.164 form, or None when what was typed is not a phone number."""
    if phone is None:
        verify_dummy()
        return _fail(REASON_INVALID_PHONE)
    user = find_user_by_phone(db, phone)
    if user is None:
        db.commit()  # end the lookup transaction: nothing is held during the dummy verification
        verify_dummy()
        return _fail(REASON_UNKNOWN_PHONE)
    bind_tenant(db, user.agency_id)  # the user is known now
    if not user.is_active:
        db.commit()
        verify_dummy()
        return _fail(REASON_INACTIVE, user)
    if agency_is_suspended(db, user.agency_id):
        db.commit()
        verify_dummy()
        return _fail(REASON_AGENCY_SUSPENDED, user)
    if user.password_hash is not None:
        db.commit()  # release the connection; the user object stays usable (no expire on commit)
        if not verify_password(password, user.password_hash):
            return _fail(REASON_BAD_PASSWORD, user)
        if needs_rehash(user.password_hash):
            user.password_hash = hash_password(password)
        return LoginResult(user, None)
    return _credential_free_login(db, user, password, now)


def _credential_free_login(db: Session, user: User, password: str, now: datetime) -> LoginResult:
    """No permanent password: only the user's latest unused temporary password can work.

    The password is verified first and only a match is spent, so wrong guesses cannot burn a
    temporary password. The spend itself is atomic and honours the 30-minute expiry.
    """
    temp = temp_passwords.latest_unused(db, user)
    db.commit()  # release the connection before Argon2 runs
    if temp is None:
        verify_dummy()
        return _fail(REASON_NO_CREDENTIALS, user)
    if not verify_password(password, temp.password_hash):
        return _fail(REASON_BAD_PASSWORD, user)
    if not temp_passwords.consume_temporary_password(db, temp.id, now):
        return _fail(REASON_TEMP_UNUSABLE, user)
    return LoginResult(user, None)
